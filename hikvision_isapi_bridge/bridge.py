import json
import logging
import re
import signal
import sys
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime

import paho.mqtt.client as mqtt
import requests
from requests.auth import HTTPDigestAuth
import urllib3

# Evitar avisos si el usuario activa HTTPS con certificado autofirmado del portero
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# ==============================================================================
# CARGA DE OPCIONES DEL COMPLEMENTO (/data/options.json)
# ==============================================================================
with open("/data/options.json", "r", encoding="utf-8") as f:
    CFG = json.load(f)

LOG_LEVEL_STR = CFG.get("log_level", "info").upper()
logging.basicConfig(
    level=getattr(logging, LOG_LEVEL_STR, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("hikvision_isapi_bridge")

DOORBELL_HOST = CFG["doorbell_host"].strip()
DOORBELL_PORT = int(CFG.get("doorbell_port", 80))
DOORBELL_HTTPS = bool(CFG.get("doorbell_use_https", False))
DOORBELL_USER = CFG["doorbell_user"].strip()
DOORBELL_PASS = CFG.get("doorbell_password", "")
SCHEME = "https" if DOORBELL_HTTPS else "http"
BASE_URL = f"{SCHEME}://{DOORBELL_HOST}:{DOORBELL_PORT}"

MQTT_HOST = CFG["mqtt_host"].strip()
MQTT_PORT = int(CFG.get("mqtt_port", 1883))
MQTT_USER = (CFG.get("mqtt_user") or "").strip()
MQTT_PASS = CFG.get("mqtt_password") or ""
BASE_TOPIC = CFG.get("base_topic", "hikvision_isapi").strip("/")
DISCOVERY_PREFIX = CFG.get("discovery_prefix", "homeassistant").strip("/")

DEVICE_ID_CFG = (CFG.get("device_identifier") or "auto").strip()
DEVICE_NAME_CFG = (CFG.get("device_name") or "auto").strip()

HEARTBEAT_SEC = int(CFG.get("heartbeat_sec", 5))
RECONNECT_CFG = int(CFG.get("reconnect_delay_sec", 0))
# Regla medida en firmware V3.9.0: libera sesion a los ~3 * heartbeat; sumamos 3 s de margen
BASE_RECONNECT_DELAY = RECONNECT_CFG if RECONNECT_CFG > 0 else (HEARTBEAT_SEC * 3 + 3)
MAX_RECONNECT_DELAY = max(int(CFG.get("max_reconnect_delay_sec", 60)), BASE_RECONNECT_DELAY)
# Backoff largo especifico para HTTP 401 (evita bloqueo de cuenta en Hikvision y el bucle del Watchdog)
AUTH_BACKOFF_STEPS = (60, 180, 300)
RESYNC_INTERVAL_SEC = int(CFG.get("resync_interval_sec", 0))
VERIFY_MODE = CFG.get("verify_door_via_acsevent", "always")
EXCEPTION_RESET_SEC = int(CFG.get("exception_reset_sec", 30))

RAW_DOORS = CFG.get("doors") or []
AVAIL_TOPIC = f"{BASE_TOPIC}/status"

# ==============================================================================
# ESTADO GLOBAL Y SINCRONIZACION DE HILOS
# ==============================================================================
running = True
stream_online = False
active_response = None
resp_lock = threading.Lock()
sync_lock = threading.Lock()
exc_timers = {}
exc_lock = threading.Lock()

# Metadatos resueltos del dispositivo y mapa de puertas activas {door_no: dict}
device_meta = {}
doors_by_no = {}


def handle_signal(signum, _frame):
    """Detiene el bucle y cierra el socket HTTP de forma ordenada."""
    global running
    log.info("Senal %s recibida: cerrando puente de forma ordenada...", signum)
    running = False
    with resp_lock:
        if active_response is not None:
            try:
                active_response.close()
            except Exception:
                pass


signal.signal(signal.SIGTERM, handle_signal)
signal.signal(signal.SIGINT, handle_signal)


def sleep_interruptible(seconds):
    """Duerme en intervalos de 1 s para responder de inmediato al apagado."""
    for _ in range(int(seconds)):
        if not running:
            break
        time.sleep(1)


def slugify(text):
    """Genera un identificador limpio apto para topicos MQTT y unique_id."""
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "_", text.lower()).strip("_")
    return cleaned or "device"


def xml_find_text(root, tag_name, default=""):
    """Busca una etiqueta XML ignorando el espacio de nombres ISAPI."""
    elem = root.find(f".//{{*}}{tag_name}")
    if elem is not None and elem.text:
        return elem.text.strip()
    return default


def build_401_detail(resp):
    """Resume de forma segura la respuesta HTTP 401 del portero sin exponer credenciales."""
    detail = ""
    try:
        raw = (resp.text or "").strip()
        if raw:
            compact = re.sub(r"\s+", " ", raw)
            detail = f" [{compact[:160]}]"
    except Exception:
        pass
    return f"Credenciales rechazadas o sesion rechazada por el portero (HTTP 401){detail}"


def isapi_get_xml(path, timeout=10):
    """Realiza una consulta GET ISAPI con Digest Auth y devuelve el arbol XML."""
    url = f"{BASE_URL}{path}"
    r = requests.get(
        url,
        auth=HTTPDigestAuth(DOORBELL_USER, DOORBELL_PASS),
        timeout=timeout,
        verify=False,
        headers={"Connection": "close"},
    )
    if r.status_code == 401:
        raise PermissionError(build_401_detail(r))
    r.raise_for_status()
    return ET.fromstring(r.text)


def load_device_and_doors_info():
    """Lee /ISAPI/System/deviceInfo y /ISAPI/AccessControl/Door/param/{n}."""
    global device_meta, doors_by_no

    dev_name = "Portero"
    model = "Hikvision Intercom"
    serial = ""
    sw_ver = ""
    hw_ver = ""

    # Dejar propagar errores de red/401 para que el arranque espere al portero real
    # y no publique entidades MQTT duplicadas con identificador/serial erroneo.
    root = isapi_get_xml("/ISAPI/System/deviceInfo")
    dev_name = xml_find_text(root, "deviceName", dev_name)
    model = xml_find_text(root, "model", model)
    serial = xml_find_text(root, "serialNumber", "")
    sw_ver = xml_find_text(root, "firmwareVersion", "")
    hw_ver = xml_find_text(root, "hardwareVersion", "")
    log.info(
        "Portero detectado: nombre='%s', modelo='%s', fw='%s', serie='%s'",
        dev_name,
        model,
        sw_ver,
        serial,
    )

    # Resolver el identifier del dispositivo en Home Assistant
    if DEVICE_ID_CFG.lower() == "auto" and serial:
        # Formato identico al add-on de pergolafabio: cada caracter ASCII a decimal
        resolved_id = "".join(str(ord(ch)) for ch in serial)
        log.info("Modo device_identifier=auto: acoplado a identifier ASCII (%s digitos)", len(resolved_id))
    elif DEVICE_ID_CFG.lower() in ("auto", "standalone", ""):
        resolved_id = f"hikvision_isapi_{slugify(serial or DOORBELL_HOST)}"
        log.info("Modo standalone/fallback: creando dispositivo independiente '%s'", resolved_id)
    else:
        resolved_id = DEVICE_ID_CFG
        log.info("Usando device_identifier manual: '%s'", resolved_id)

    resolved_name = dev_name if DEVICE_NAME_CFG.lower() in ("", "auto") else DEVICE_NAME_CFG

    device_payload = {
        "identifiers": [resolved_id],
        "name": resolved_name,
        "manufacturer": "Hikvision",
        "model": model,
    }
    if sw_ver:
        device_payload["sw_version"] = sw_ver
    if hw_ver:
        device_payload["hw_version"] = hw_ver

    device_meta = {
        "serial": serial,
        "serial_slug": slugify(serial or DOORBELL_HOST),
        "device_payload": device_payload,
    }

    # Cargar y resolver nombres de cada puerta configurada
    doors_by_no = {}
    for entry in RAW_DOORS:
        door_no = int(entry["door_no"])
        raw_name = (entry.get("name") or "").strip()
        resolved_door_name = raw_name

        if raw_name.lower() in ("", "auto"):
            try:
                d_root = isapi_get_xml(f"/ISAPI/AccessControl/Door/param/{door_no}")
                api_name = xml_find_text(d_root, "doorName", "")
                if api_name:
                    resolved_door_name = api_name
                    log.info("Puerta %s: nombre leido del portero -> '%s'", door_no, resolved_door_name)
                else:
                    resolved_door_name = f"Puerta {door_no}"
            except (PermissionError, requests.exceptions.ConnectionError, requests.exceptions.Timeout):
                raise
            except Exception as err:
                log.warning("No se pudo leer Door/param/%s (%s); usando nombre generico.", door_no, err)
                resolved_door_name = f"Puerta {door_no}"

        doors_by_no[door_no] = {
            "door_no": door_no,
            "name": resolved_door_name,
            "enable_door_sensor": bool(entry.get("enable_door_sensor", True)),
            "invert_logic": bool(entry.get("invert_logic", False)),
            "device_class": entry.get("device_class", "door"),
            "icon": (entry.get("icon") or "").strip(),
            "enable_lock_sensor": bool(entry.get("enable_lock_sensor", False)),
            "enable_exception_sensor": bool(entry.get("enable_exception_sensor", False)),
        }


def should_verify_with_acsevent():
    """Indica si debemos confirmar el doorNo real consultando AcsEvent al llegar un evento."""
    if VERIFY_MODE == "always":
        return True
    if VERIFY_MODE == "never":
        return False
    return len(doors_by_no) > 1 or any(d > 1 for d in doors_by_no)


def entity_topics(door_no, kind):
    """Devuelve los topicos de discovery, estado y atributos para una entidad."""
    s_slug = device_meta["serial_slug"]
    node_id = f"hikvision_isapi_{s_slug}"
    obj_id = f"door_{door_no}_{kind}"
    disc = f"{DISCOVERY_PREFIX}/binary_sensor/{node_id}/{obj_id}/config"
    state = f"{BASE_TOPIC}/door_{door_no}/{kind}/state"
    attr = f"{BASE_TOPIC}/door_{door_no}/{kind}/attributes"
    uid = f"{node_id}_{obj_id}"
    return disc, state, attr, uid


def publish_discovery(client):
    """Publica MQTT Discovery para cada sensor habilitado (y limpia los deshabilitados)."""
    dev_payload = device_meta["device_payload"]

    for door_no, dcfg in doors_by_no.items():
        dname = dcfg["name"]

        # 1. Sensor de contacto de puerta (minor 25/26)
        disc, state, attr, uid = entity_topics(door_no, "contact")
        if dcfg["enable_door_sensor"]:
            payload = {
                "name": dname,
                "unique_id": uid,
                "state_topic": state,
                "json_attributes_topic": attr,
                "availability_topic": AVAIL_TOPIC,
                "payload_available": "online",
                "payload_not_available": "offline",
                "payload_on": "ON",
                "payload_off": "OFF",
                "device": dev_payload,
            }
            if dcfg["device_class"] and dcfg["device_class"] != "none":
                payload["device_class"] = dcfg["device_class"]
            if dcfg["icon"]:
                payload["icon"] = dcfg["icon"]
            client.publish(disc, json.dumps(payload), qos=1, retain=True)
            log.info("Discovery publicado: Puerta %s (%s) -> contacto", door_no, dname)
        else:
            # Payload vacio con retain=True elimina entidades previas si se desactivaron
            client.publish(disc, "", qos=1, retain=True)

        # 2. Sensor de cerradura / rele (minor 21/22)
        disc, state, attr, uid = entity_topics(door_no, "lock")
        if dcfg["enable_lock_sensor"]:
            payload = {
                "name": f"{dname} Cerradura",
                "unique_id": uid,
                "device_class": "lock",
                "state_topic": state,
                "json_attributes_topic": attr,
                "availability_topic": AVAIL_TOPIC,
                "payload_available": "online",
                "payload_not_available": "offline",
                # En HA device_class=lock: ON = desbloqueada (abierta), OFF = bloqueada
                "payload_on": "ON",
                "payload_off": "OFF",
                "device": dev_payload,
            }
            if dcfg["icon"]:
                payload["icon"] = dcfg["icon"]
            client.publish(disc, json.dumps(payload), qos=1, retain=True)
            log.info("Discovery publicado: Puerta %s (%s) -> cerradura", door_no, dname)
        else:
            client.publish(disc, "", qos=1, retain=True)

        # 3. Sensor de excepcion / puerta forzada o dejada abierta (minor 92/216)
        disc, state, attr, uid = entity_topics(door_no, "exception")
        if dcfg["enable_exception_sensor"]:
            payload = {
                "name": f"{dname} Alerta",
                "unique_id": uid,
                "device_class": "problem",
                "state_topic": state,
                "json_attributes_topic": attr,
                "availability_topic": AVAIL_TOPIC,
                "payload_available": "online",
                "payload_not_available": "offline",
                "payload_on": "ON",
                "payload_off": "OFF",
                "device": dev_payload,
            }
            client.publish(disc, json.dumps(payload), qos=1, retain=True)
            log.info("Discovery publicado: Puerta %s (%s) -> alerta", door_no, dname)
        else:
            client.publish(disc, "", qos=1, retain=True)


def publish_availability(client, online):
    """Publica el estado de disponibilidad global del puente en MQTT."""
    global stream_online
    stream_online = online
    val = "online" if online else "offline"
    client.publish(AVAIL_TOPIC, val, qos=1, retain=True)
    log.info("Disponibilidad publicada: %s", val)


def publish_entity_state(client, door_no, kind, is_on, minor_code, event_time, source):
    """Publica estado ON/OFF y atributos JSON de una entidad concreta."""
    _disc, state_topic, attr_topic, _uid = entity_topics(door_no, kind)
    state_str = "ON" if is_on else "OFF"
    attrs = {
        "door_no": door_no,
        "door_name": doors_by_no[door_no]["name"],
        "last_minor": minor_code,
        "last_event_time": event_time,
        "source": source,
    }
    client.publish(state_topic, state_str, qos=1, retain=True)
    client.publish(attr_topic, json.dumps(attrs), qos=1, retain=True)
    log.info(
        "[Puerta %s - %s] %s -> %s (minor=%s, fecha=%s, origen=%s)",
        door_no,
        doors_by_no[door_no]["name"],
        kind,
        state_str,
        minor_code,
        event_time,
        source,
    )


def cancel_exception_timer(door_no):
    """Cancela cualquier temporizador pendiente de rearme de alerta para esa puerta."""
    with exc_lock:
        t = exc_timers.pop(door_no, None)
        if t is not None:
            t.cancel()


def trigger_exception(client, door_no, minor_code, event_time, source):
    """Activa el sensor de alerta y programa su rearme automatico si corresponde."""
    dcfg = doors_by_no.get(door_no)
    if not dcfg or not dcfg["enable_exception_sensor"]:
        return

    cancel_exception_timer(door_no)
    publish_entity_state(client, door_no, "exception", True, minor_code, event_time, source)

    if EXCEPTION_RESET_SEC > 0:
        def _reset():
            publish_entity_state(client, door_no, "exception", False, 0, event_time, "auto_reset")

        timer = threading.Timer(EXCEPTION_RESET_SEC, _reset)
        timer.daemon = True
        with exc_lock:
            exc_timers[door_no] = timer
        timer.start()


def query_acsevent_page(minor_code, position=0, max_results=30):
    """Consulta una pagina de eventos en /ISAPI/AccessControl/AcsEvent."""
    url = f"{BASE_URL}/ISAPI/AccessControl/AcsEvent?format=json"
    body = {
        "AcsEventCond": {
            "searchID": "1",
            "searchResultPosition": position,
            "maxResults": max_results,
            "major": 5,
            "minor": minor_code,
            "timeReverseOrder": True,
        }
    }
    r = requests.post(
        url,
        auth=HTTPDigestAuth(DOORBELL_USER, DOORBELL_PASS),
        json=body,
        timeout=10,
        verify=False,
        headers={"Connection": "close"},
    )
    if r.status_code == 401:
        raise PermissionError(build_401_detail(r))
    r.raise_for_status()
    return r.json().get("AcsEvent", {})


def find_latest_events_by_door(minor_code, target_doors, max_pages=25):
    """
    Pagina AcsEvent para un minor concreto hasta encontrar el registro mas reciente
    de cada puerta solicitada (el firmware V3.9.0 ignora doorNo en AcsEventCond).
    """
    found = {}
    remaining = set(target_doors)
    if not remaining:
        return found

    page_size = 30
    for page in range(max_pages):
        if not running or not remaining:
            break
        data = query_acsevent_page(minor_code, position=page * page_size, max_results=page_size)
        info_list = data.get("InfoList") or []
        if not info_list:
            break

        for item in info_list:
            dno = item.get("doorNo")
            if dno in remaining:
                found[dno] = item
                remaining.remove(dno)
                if not remaining:
                    break

        if data.get("responseStatusStrg") != "MORE":
            break

    return found


def parse_local_dt(ts_str):
    """Convierte las fechas de subscribeEvent (ISO) o AcsEvent a datetime naive local."""
    if not ts_str:
        return None
    clean = ts_str.strip().replace("T", " ")
    # Eliminar sufijo de zona horaria (+01:00 / Z) para comparar en reloj local del portero
    clean = re.sub(r"(Z|[+-]\d{2}:?\d{2})$", "", clean)
    try:
        return datetime.strptime(clean[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def resolve_true_door_no(minor_code, stream_dt_str, fallback_door_no):
    """
    Confirma el doorNo autentico consultando los ultimos eventos en AcsEvent.
    Corrige el fallo de firmware V3.9.0 donde subscribeEvent siempre envia doorNo=1.
    """
    target_dt = parse_local_dt(stream_dt_str)

    for attempt in range(2):
        try:
            data = query_acsevent_page(minor_code=0, position=0, max_results=10)
            info_list = data.get("InfoList") or []
            for item in info_list:
                if item.get("minor") != minor_code:
                    continue
                item_dt = parse_local_dt(item.get("time", ""))
                if target_dt is None or item_dt is None:
                    return int(item.get("doorNo", fallback_door_no))
                if abs((target_dt - item_dt).total_seconds()) <= 5:
                    true_door = int(item.get("doorNo", fallback_door_no))
                    log.debug(
                        "doorNo verificado por AcsEvent: stream=%s -> real=%s (minor=%s)",
                        fallback_door_no,
                        true_door,
                        minor_code,
                    )
                    return true_door
        except PermissionError:
            raise
        except Exception as err:
            log.warning("Error verificando doorNo en AcsEvent: %s", err)
            return fallback_door_no

        if attempt == 0:
            time.sleep(0.3)

    log.debug("No hubo coincidencia reciente en AcsEvent para minor=%s; usando doorNo=%s", minor_code, fallback_door_no)
    return fallback_door_no


def sync_all_doors(client, reason="inicio"):
    """Resincroniza desde AcsEvent el estado real de todas las puertas habilitadas."""
    with sync_lock:
        try:
            contact_doors = [d for d, c in doors_by_no.items() if c["enable_door_sensor"]]
            lock_doors = [d for d, c in doors_by_no.items() if c["enable_lock_sensor"]]
            exc_doors = [d for d, c in doors_by_no.items() if c["enable_exception_sensor"]]

            if contact_doors:
                ev25_map = find_latest_events_by_door(25, contact_doors)
                ev26_map = find_latest_events_by_door(26, contact_doors)
                for dno in contact_doors:
                    e25 = ev25_map.get(dno)
                    e26 = ev26_map.get(dno)
                    t25 = e25.get("time", "") if e25 else ""
                    t26 = e26.get("time", "") if e26 else ""

                    if t25 and (not t26 or t25 >= t26):
                        is_open = not doors_by_no[dno]["invert_logic"]
                        publish_entity_state(client, dno, "contact", is_open, 25, t25, f"AcsEvent:{reason}")
                    elif t26:
                        is_open = bool(doors_by_no[dno]["invert_logic"])
                        publish_entity_state(client, dno, "contact", is_open, 26, t26, f"AcsEvent:{reason}")
                    else:
                        # El firmware no ofrece lectura directa del pin; queda en unknown hasta el primer cambio
                        log.warning(
                            "Puerta %s (%s): sin eventos 25/26 en AcsEvent. "
                            "Se mantiene en estado 'Desconocido' hasta la primera apertura o cierre.",
                            dno,
                            doors_by_no[dno]["name"],
                        )

            if lock_doors:
                ev21_map = find_latest_events_by_door(21, lock_doors)
                ev22_map = find_latest_events_by_door(22, lock_doors)
                for dno in lock_doors:
                    e21 = ev21_map.get(dno)
                    e22 = ev22_map.get(dno)
                    t21 = e21.get("time", "") if e21 else ""
                    t22 = e22.get("time", "") if e22 else ""
                    if t21 and (not t22 or t21 > t22):
                        publish_entity_state(client, dno, "lock", True, 21, t21, f"AcsEvent:{reason}")
                    else:
                        publish_entity_state(client, dno, "lock", False, 22 if t22 else 0, t22, f"AcsEvent:{reason}")

            for dno in exc_doors:
                publish_entity_state(client, dno, "exception", False, 0, "", f"init:{reason}")

            return True
        except PermissionError:
            raise
        except Exception as err:
            log.error("Error durante resincronizacion AcsEvent (%s): %s", reason, err)
            return False


def on_mqtt_connect(client, _userdata, _flags, reason_code, _properties):
    """Al conectar con MQTT publica Discovery y se suscribe al arranque de Home Assistant."""
    if reason_code == 0:
        log.info("Conectado al broker MQTT %s:%s", MQTT_HOST, MQTT_PORT)
        publish_discovery(client)
        client.subscribe(f"{DISCOVERY_PREFIX}/status", qos=1)
        if stream_online:
            publish_availability(client, True)
    else:
        log.error("Error al conectar con el broker MQTT (codigo=%s)", reason_code)


def sync_all_doors_safe(client, reason="background"):
    """Envuelve sync_all_doors para hilos en segundo plano sin lanzar excepciones no controladas."""
    try:
        sync_all_doors(client, reason=reason)
    except PermissionError as err:
        log.warning("Resincronizacion AcsEvent (%s) rechazada con 401: %s", reason, err)


def on_mqtt_message(client, _userdata, msg):
    """Si Home Assistant arranca o recarga MQTT, reenvia Discovery y resincroniza."""
    payload = msg.payload.decode("utf-8", errors="ignore").strip()
    if msg.topic == f"{DISCOVERY_PREFIX}/status" and payload == "online":
        log.info("Home Assistant online: reenviando Discovery y sincronizando puertas...")
        publish_discovery(client)
        threading.Thread(
            target=sync_all_doors_safe,
            args=(client, "ha_startup"),
            daemon=True,
        ).start()
        if stream_online:
            publish_availability(client, True)


def handle_stream_json(client, data):
    """Procesa cada bloque JSON recibido en tiempo real desde subscribeEvent."""
    event_type = data.get("eventType")

    if event_type == "heartBeat":
        log.debug("heartBeat recibido (%s)", data.get("dateTime", ""))
        if not stream_online:
            log.info("Stream subscribeEvent activo (primer heartBeat recibido).")
            sync_all_doors(client, reason="stream_conectado")
            publish_availability(client, True)
        return

    if event_type != "AccessControllerEvent":
        return

    ace = data.get("AccessControllerEvent") or {}
    # Ignorar eventos historicos antiguos enviados al abrir la conexion
    if ace.get("currentEvent") is not True:
        return

    major = ace.get("majorEventType")
    minor = ace.get("subEventType")
    if major != 5 or minor not in (21, 22, 25, 26, 92, 216):
        log.debug("Evento ignorado: major=%s minor=%s", major, minor)
        return

    ev_time = data.get("dateTime", "")
    raw_door = int(ace.get("doorNo", 1))
    door_no = resolve_true_door_no(minor, ev_time, raw_door) if should_verify_with_acsevent() else raw_door

    dcfg = doors_by_no.get(door_no)
    if not dcfg:
        log.debug("Evento minor=%s de puerta %s ignorado (puerta no configurada).", minor, door_no)
        return

    if not stream_online:
        publish_availability(client, True)

    if minor in (25, 26) and dcfg["enable_door_sensor"]:
        is_open = (minor == 25)
        if dcfg["invert_logic"]:
            is_open = not is_open
        publish_entity_state(client, door_no, "contact", is_open, minor, ev_time, "subscribeEvent")
        # Si la puerta se cierra (26), limpiamos automaticamente cualquier alerta activa
        if minor == 26 and dcfg["enable_exception_sensor"]:
            cancel_exception_timer(door_no)
            publish_entity_state(client, door_no, "exception", False, 26, ev_time, "door_closed")

    elif minor in (21, 22) and dcfg["enable_lock_sensor"]:
        is_unlocked = (minor == 21)
        publish_entity_state(client, door_no, "lock", is_unlocked, minor, ev_time, "subscribeEvent")

    elif minor in (92, 216) and dcfg["enable_exception_sensor"]:
        trigger_exception(client, door_no, minor, ev_time, "subscribeEvent")


def run_periodic_resync(client):
    """Hilo opcional de resincronizacion periodica (solo activo si resync_interval_sec > 0)."""
    while running:
        sleep_interruptible(RESYNC_INTERVAL_SEC)
        if running and stream_online:
            log.info("Ejecutando resincronizacion periodica AcsEvent...")
            sync_all_doors_safe(client, reason="periodica")


def run_subscribe_loop(client):
    """Mantiene abierto subscribeEvent en modo all con watchdog y reconexion segura."""
    global active_response
    url = f"{BASE_URL}/ISAPI/Event/notification/subscribeEvent"
    xml_body = (
        '<SubscribeEvent version="2.0" xmlns="http://www.isapi.org/ver20/XMLSchema">'
        f"<heartbeat>{HEARTBEAT_SEC}</heartbeat>"
        "<eventMode>all</eventMode>"
        "</SubscribeEvent>"
    ).encode("utf-8")
    read_timeout = HEARTBEAT_SEC * 3 + 4
    current_backoff = BASE_RECONNECT_DELAY
    auth_attempts = 0

    while running:
        resp = None
        auth_error = False
        auth_wait_sec = AUTH_BACKOFF_STEPS[0]
        try:
            log.info(
                "Abriendo subscribeEvent en %s (heartbeat=%ss, timeout=%ss)...",
                url,
                HEARTBEAT_SEC,
                read_timeout,
            )
            resp = requests.post(
                url,
                auth=HTTPDigestAuth(DOORBELL_USER, DOORBELL_PASS),
                data=xml_body,
                headers={"Content-Type": "application/xml", "Connection": "close"},
                stream=True,
                verify=False,
                timeout=(10, read_timeout),
            )
            with resp_lock:
                active_response = resp

            if resp.status_code == 401:
                # No terminar el proceso con sys.exit(1): el Watchdog del Supervisor lo reiniciaria
                # en bucle rapido y acabaria dejandolo en estado 'error' permanente.
                raise PermissionError(build_401_detail(resp))

            if resp.status_code != 200:
                log.warning("HTTP %s al abrir subscribeEvent: %s", resp.status_code, resp.text[:200])
                raise RuntimeError(f"HTTP {resp.status_code}")

            # Parser incremental de bloques JSON sobre multipart/form-data (decodificando bytes a UTF-8)
            collecting = False
            depth = 0
            in_string = False
            escape = False
            buf = []

            for raw_bytes in resp.iter_lines(chunk_size=1, decode_unicode=False):
                if not running:
                    break
                if not raw_bytes:
                    continue

                raw_line = raw_bytes.decode("utf-8", errors="replace") if isinstance(raw_bytes, bytes) else raw_bytes
                line = raw_line.strip()

                if not collecting and ("Device hardware error" in line or "Device Error" in line):
                    log.warning("El portero devolvio 'Device hardware error' (sesion previa liberandose).")
                    break

                if not collecting:
                    if line.startswith("{"):
                        collecting = True
                        depth = 0
                        in_string = False
                        escape = False
                        buf = []
                    else:
                        continue

                buf.append(raw_line)
                for ch in raw_line:
                    if escape:
                        escape = False
                        continue
                    if ch == "\\" and in_string:
                        escape = True
                        continue
                    if ch == '"':
                        in_string = not in_string
                        continue
                    if not in_string:
                        if ch == "{":
                            depth += 1
                        elif ch == "}":
                            depth -= 1

                if depth == 0:
                    collecting = False
                    raw_json = "\n".join(buf)
                    try:
                        parsed = json.loads(raw_json)
                        handle_stream_json(client, parsed)
                        # Conexion confirmada sana: reiniciar backoff al valor base
                        current_backoff = BASE_RECONNECT_DELAY
                        auth_attempts = 0
                    except json.JSONDecodeError as err:
                        log.debug("Bloque JSON parcial ignorado: %s", err)
                elif len(buf) > 500:
                    collecting = False
                    buf = []

        except PermissionError as err:
            auth_error = True
            auth_wait_sec = AUTH_BACKOFF_STEPS[min(auth_attempts, len(AUTH_BACKOFF_STEPS) - 1)]
            auth_attempts += 1
            log.error(
                "%s. Esperando %ss antes de reintentar (evita bloqueo de cuenta y parada definitiva del complemento).",
                err,
                auth_wait_sec,
            )
        except requests.exceptions.ReadTimeout:
            log.warning("Watchdog: sin heartBeat tras %ss. Forzando reconexion...", read_timeout)
        except Exception as err:
            if running:
                log.warning("Stream subscribeEvent interrumpido: %s", err)
        finally:
            with resp_lock:
                active_response = None
            if resp is not None:
                try:
                    resp.close()
                except Exception:
                    pass

        if running:
            publish_availability(client, False)
            if auth_error:
                sleep_interruptible(auth_wait_sec)
            else:
                auth_attempts = 0
                log.info("Esperando %ss a que el portero libere la sesion...", current_backoff)
                sleep_interruptible(current_backoff)
                current_backoff = min(current_backoff + 5, MAX_RECONNECT_DELAY)


def main():
    if not DOORBELL_PASS:
        log.error("Falta configurar 'doorbell_password' en la pestana Configuracion del complemento.")
        sys.exit(1)

    if not RAW_DOORS:
        log.error("Debe configurar al menos una entrada en la lista 'doors'.")
        sys.exit(1)

    log.info(
        "Iniciando puente Hikvision ISAPI -> MQTT (reconnect base=%ss, verify_door=%s)",
        BASE_RECONNECT_DELAY,
        VERIFY_MODE,
    )

    # Esperar hasta leer deviceInfo y nombres reales del portero para evitar entidades MQTT duplicadas
    # y permitir recuperacion automatica si HA arranca antes que el portero o tras un 401 transitorio.
    init_backoff = BASE_RECONNECT_DELAY
    init_auth_attempts = 0
    while running:
        try:
            load_device_and_doors_info()
            break
        except PermissionError as err:
            wait_s = AUTH_BACKOFF_STEPS[min(init_auth_attempts, len(AUTH_BACKOFF_STEPS) - 1)]
            init_auth_attempts += 1
            log.error(
                "%s. Esperando %ss antes de reintentar arranque (evita bloqueo de cuenta y bucle del Supervisor).",
                err,
                wait_s,
            )
            sleep_interruptible(wait_s)
        except Exception as err:
            init_auth_attempts = 0
            log.warning(
                "Portero no accesible durante el arranque (%s). Reintentando en %ss...",
                err,
                init_backoff,
            )
            sleep_interruptible(init_backoff)
            init_backoff = min(init_backoff + 5, MAX_RECONNECT_DELAY)

    if not running:
        log.info("Puente detenido antes de completar la conexion inicial.")
        return

    client = mqtt.Client(
        mqtt.CallbackAPIVersion.VERSION2,
        client_id=f"hikvision_isapi_{device_meta['serial_slug']}",
    )
    if MQTT_USER:
        client.username_pw_set(MQTT_USER, MQTT_PASS)

    # Ultima voluntad MQTT (LWT): marca offline si el contenedor cae inesperadamente
    client.will_set(AVAIL_TOPIC, "offline", qos=1, retain=True)
    client.on_connect = on_mqtt_connect
    client.on_message = on_mqtt_message

    log.info("Conectando al broker MQTT %s:%s...", MQTT_HOST, MQTT_PORT)
    client.connect_async(MQTT_HOST, MQTT_PORT, keepalive=30)
    client.loop_start()

    if RESYNC_INTERVAL_SEC > 0:
        threading.Thread(target=run_periodic_resync, args=(client,), daemon=True).start()

    try:
        # Sincronizacion inicial inmediata por AcsEvent antes de abrir subscribeEvent
        sync_all_doors_safe(client, reason="arranque")
        run_subscribe_loop(client)
    finally:
        publish_availability(client, False)
        client.loop_stop()
        client.disconnect()
        log.info("Puente detenido correctamente.")


if __name__ == "__main__":
    main()
