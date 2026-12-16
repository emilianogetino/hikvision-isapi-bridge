import asyncio
import json
import logging
import re
import signal
import ssl
import sys

import paho.mqtt.client as mqtt
from aiohikvision import (
    BadCredentials,
    BehaviourPatch,
    DoorNumber,
    HikvisionClient,
    HikvisionError,
    LockedOut,
    Subscription,
    Unreachable,
)
from aiohikvision.isapi.wire.faults import AuthHiccup
from aiohikvision.isapi.wire.feed import StreamBehaviour
from aiohikvision.services.events import Events
from aiohikvision.services.intercom.access_log import AccessLog, DoorEvent, door_event_of
from aiohikvision.services.settings.doors import read_name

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

# Rechazos de credenciales (HTTP 401): se reintentan con AUTH_BACKOFF_STEPS
AUTH_ERRORS = (BadCredentials, LockedOut, AuthHiccup)
# Eventos de AcsEvent que activan el sensor de alerta (minor 92 y 216)
EXCEPTION_EVENTS = (DoorEvent.ABNORMALLY_UNLOCKED, DoorEvent.NOT_CLOSED)

# ==============================================================================
# ESTADO GLOBAL
# ==============================================================================
stream_online = False
sync_lock = asyncio.Lock()
exc_timers = {}
background_tasks = set()

# Metadatos resueltos del dispositivo y mapa de puertas activas {door_no: dict}
device_meta = {}
doors_by_no = {}


def run_in_background(coroutine):
    """Lanza una corrutina y guarda su referencia hasta que termine."""
    task = asyncio.create_task(coroutine)
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)


def slugify(text):
    """Genera un identificador limpio apto para topicos MQTT y unique_id."""
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "_", text.lower()).strip("_")
    return cleaned or "device"


def describe_error(err):
    """Resume un error del portero: su tipo y lo que dijo, sin credenciales."""
    return f"{type(err).__name__}: {err}" if str(err) else type(err).__name__


def build_ssl_context():
    """Acepta el certificado autofirmado del portero si el usuario activa HTTPS."""
    if not DOORBELL_HTTPS:
        return None
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


def door_number_source():
    """
    Indica de donde sale el doorNo de cada evento: del propio evento o de AcsEvent.
    AcsEvent corrige el fallo de firmware V3.9.0 donde subscribeEvent siempre envia doorNo=1.
    """
    if VERIFY_MODE == "never":
        return DoorNumber.EVENT
    if VERIFY_MODE == "always" or len(RAW_DOORS) > 1 or any(int(d["door_no"]) > 1 for d in RAW_DOORS):
        return DoorNumber.ACCESS_LOG
    return DoorNumber.EVENT


async def load_device_and_doors_info(hikvision):
    """Conecta con el portero y lee su identidad y el nombre de cada puerta configurada."""
    global device_meta, doors_by_no

    # Dejar propagar errores de red/401 para que el arranque espere al portero real
    # y no publique entidades MQTT duplicadas con identificador/serial erroneo.
    device = await hikvision.connect(
        DOORBELL_HOST,
        DOORBELL_USER,
        DOORBELL_PASS,
        port=DOORBELL_PORT,
        https=DOORBELL_HTTPS,
        ssl_context=build_ssl_context(),
    )
    dev_name = device.identity.name
    model = device.identity.model
    serial = device.identity.serial
    # "V3.9.0 build 250929" -> "V3.9.0"
    sw_ver = str(device.identity.firmware).partition(" build ")[0]
    hw_ver = device.identity.hardware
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
                api_name = await read_name(device.link, door_no)
                if api_name:
                    resolved_door_name = api_name
                    log.info("Puerta %s: nombre leido del portero -> '%s'", door_no, resolved_door_name)
                else:
                    resolved_door_name = f"Puerta {door_no}"
            except (*AUTH_ERRORS, Unreachable):
                raise
            except HikvisionError as err:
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

    return device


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
    timer = exc_timers.pop(door_no, None)
    if timer is not None:
        timer.cancel()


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

        exc_timers[door_no] = asyncio.get_running_loop().call_later(EXCEPTION_RESET_SEC, _reset)


def format_time(moment):
    """Escribe la fecha de un evento en el reloj del portero (sin zona si el portero no la indica)."""
    if moment is None:
        return ""
    # aiohikvision lee como UTC las fechas que AcsEvent da sin zona horaria
    return (moment.replace(tzinfo=None) if not moment.utcoffset() else moment).isoformat()


async def find_last_change(access_log, events, doors):
    """
    Busca en AcsEvent cual de dos eventos opuestos (p. ej. cierre y apertura) fue el ultimo en cada puerta.
    Devuelve {door_no: (evento, fecha)}, sin las puertas que no tienen ninguno. A igual fecha gana el segundo.
    """
    last = {}
    for event in events:
        for door_no, frame in (await access_log.latest(event, doors)).items():
            moment = frame.device_time
            if moment is not None and (door_no not in last or moment >= last[door_no][1]):
                last[door_no] = (event, moment)
    return last


async def sync_all_doors(client, device, reason="inicio"):
    """Resincroniza desde AcsEvent el estado real de todas las puertas habilitadas."""
    async with sync_lock:
        try:
            access_log = AccessLog(device.link)
            contact_doors = [d for d, c in doors_by_no.items() if c["enable_door_sensor"]]
            lock_doors = [d for d, c in doors_by_no.items() if c["enable_lock_sensor"]]
            exc_doors = [d for d, c in doors_by_no.items() if c["enable_exception_sensor"]]

            if contact_doors:
                last = await find_last_change(access_log, (DoorEvent.CLOSED, DoorEvent.OPENED), contact_doors)
                for dno in contact_doors:
                    if dno not in last:
                        # El firmware no ofrece lectura directa del pin; queda en unknown hasta el primer cambio
                        log.warning(
                            "Puerta %s (%s): sin eventos 25/26 en AcsEvent. "
                            "Se mantiene en estado 'Desconocido' hasta la primera apertura o cierre.",
                            dno,
                            doors_by_no[dno]["name"],
                        )
                        continue
                    event, moment = last[dno]
                    is_open = (event is DoorEvent.OPENED) != doors_by_no[dno]["invert_logic"]
                    publish_entity_state(
                        client, dno, "contact", is_open, event.minor, format_time(moment), f"AcsEvent:{reason}"
                    )

            if lock_doors:
                last = await find_last_change(access_log, (DoorEvent.UNLOCKED, DoorEvent.LOCKED), lock_doors)
                for dno in lock_doors:
                    event, moment = last.get(dno, (None, None))
                    publish_entity_state(
                        client,
                        dno,
                        "lock",
                        event is DoorEvent.UNLOCKED,
                        event.minor if event else 0,
                        format_time(moment),
                        f"AcsEvent:{reason}",
                    )

            for dno in exc_doors:
                publish_entity_state(client, dno, "exception", False, 0, "", f"init:{reason}")
        except AUTH_ERRORS:
            raise
        except HikvisionError as err:
            log.error("Error durante resincronizacion AcsEvent (%s): %s", reason, describe_error(err))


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


async def sync_all_doors_safe(client, device, reason="background"):
    """Envuelve sync_all_doors para tareas en segundo plano sin lanzar excepciones no controladas."""
    try:
        await sync_all_doors(client, device, reason=reason)
    except AUTH_ERRORS as err:
        log.warning("Resincronizacion AcsEvent (%s) rechazada: %s", reason, describe_error(err))


def on_mqtt_message(client, userdata, msg):
    """Si Home Assistant arranca o recarga MQTT, reenvia Discovery y resincroniza."""
    payload = msg.payload.decode("utf-8", errors="ignore").strip()
    if msg.topic == f"{DISCOVERY_PREFIX}/status" and payload == "online":
        log.info("Home Assistant online: reenviando Discovery y sincronizando puertas...")
        publish_discovery(client)
        # paho llama desde su propio hilo: la resincronizacion se ejecuta en el bucle de asyncio
        loop, device = userdata
        loop.call_soon_threadsafe(
            lambda: run_in_background(sync_all_doors_safe(client, device, reason="ha_startup"))
        )
        if stream_online:
            publish_availability(client, True)


def handle_stream_event(client, frame):
    """Procesa en tiempo real cada evento de puerta recibido desde subscribeEvent."""
    event = door_event_of(frame)
    door_no = frame.extra.get("door") or 1
    dcfg = doors_by_no.get(door_no)
    if event is None or not dcfg:
        log.debug("Evento ignorado: tipo=%s puerta=%s", frame.raw_type, door_no)
        return

    ev_time = format_time(frame.device_time)

    if event in (DoorEvent.OPENED, DoorEvent.CLOSED) and dcfg["enable_door_sensor"]:
        is_open = (event is DoorEvent.OPENED) != dcfg["invert_logic"]
        publish_entity_state(client, door_no, "contact", is_open, event.minor, ev_time, "subscribeEvent")
        # Si la puerta se cierra (26), limpiamos automaticamente cualquier alerta activa
        if event is DoorEvent.CLOSED and dcfg["enable_exception_sensor"]:
            cancel_exception_timer(door_no)
            publish_entity_state(client, door_no, "exception", False, event.minor, ev_time, "door_closed")

    elif event in (DoorEvent.UNLOCKED, DoorEvent.LOCKED) and dcfg["enable_lock_sensor"]:
        is_unlocked = event is DoorEvent.UNLOCKED
        publish_entity_state(client, door_no, "lock", is_unlocked, event.minor, ev_time, "subscribeEvent")

    elif event in EXCEPTION_EVENTS:
        trigger_exception(client, door_no, event.minor, ev_time, "subscribeEvent")


async def run_periodic_resync(client, device):
    """Tarea opcional de resincronizacion periodica (solo activa si resync_interval_sec > 0)."""
    while True:
        await asyncio.sleep(RESYNC_INTERVAL_SEC)
        if stream_online:
            log.info("Ejecutando resincronizacion periodica AcsEvent...")
            await sync_all_doors_safe(client, device, reason="periodica")


async def run_subscription(client, device):
    """
    Mantiene una suscripcion a subscribeEvent en modo all hasta que se corta.
    Devuelve si llego a funcionar y el error que la corto (None si fue silencio o cierre).
    """
    frames = asyncio.Queue()
    connected = asyncio.Event()
    ended = asyncio.get_running_loop().create_future()

    def on_state(is_connected, fault):
        if is_connected:
            connected.set()
        elif not ended.done():
            ended.set_result(fault)

    async def process_events():
        await connected.wait()
        await sync_all_doors(client, device, reason="stream_conectado")
        log.info("Stream subscribeEvent activo.")
        publish_availability(client, True)
        while True:
            frame = await frames.get()
            # Con las credenciales rechazadas no se puede verificar doorNo en AcsEvent
            device.link.raise_if_blocked()
            async with sync_lock:
                handle_stream_event(client, frame)

    # Se crea aqui y no con device.events, que falta si el portero no anuncia sus eventos
    feed = Events(device.link, device.behaviours).subscribe(
        frames.put_nowait, on_state, Subscription(heartbeat=HEARTBEAT_SEC)
    )
    reader = asyncio.create_task(feed.run())
    worker = asyncio.create_task(process_events())
    try:
        await asyncio.wait((reader, worker, ended), return_when=asyncio.FIRST_COMPLETED)
        if ended.done():
            fault = ended.result()
        else:
            fault = worker.exception() if worker.done() else None
        if feed.behaviour is StreamBehaviour.QUIET:
            log.warning("Watchdog: sin heartBeat tras %ss. Forzando reconexion...", feed.silence_limit)
        return bool(feed.stats.heartbeats or feed.stats.frames), fault
    finally:
        reader.cancel()
        worker.cancel()
        await asyncio.gather(reader, worker, return_exceptions=True)


async def run_subscribe_loop(client, device):
    """Reabre subscribeEvent cada vez que se corta, con espera segura entre intentos."""
    current_backoff = BASE_RECONNECT_DELAY
    auth_attempts = 0

    while True:
        log.info("Abriendo subscribeEvent en %s (heartbeat=%ss)...", DOORBELL_HOST, HEARTBEAT_SEC)
        worked, fault = await run_subscription(client, device)
        publish_availability(client, False)
        if worked:
            # Conexion confirmada sana: reiniciar backoff al valor base
            current_backoff = BASE_RECONNECT_DELAY
            auth_attempts = 0

        if isinstance(fault, AUTH_ERRORS):
            wait_s = AUTH_BACKOFF_STEPS[min(auth_attempts, len(AUTH_BACKOFF_STEPS) - 1)]
            auth_attempts += 1
            log.error(
                "%s. Esperando %ss antes de reintentar (evita bloqueo de cuenta y parada definitiva del complemento).",
                describe_error(fault),
                wait_s,
            )
            await asyncio.sleep(wait_s)
            # Tras un rechazo, aiohikvision no envia nada mas hasta recibir credenciales de nuevo
            device.link.replace_credentials(DOORBELL_USER, DOORBELL_PASS)
            continue

        auth_attempts = 0
        if fault is not None:
            log.warning("Stream subscribeEvent interrumpido: %s", describe_error(fault))
        log.info("Esperando %ss a que el portero libere la sesion...", current_backoff)
        await asyncio.sleep(current_backoff)
        current_backoff = min(current_backoff + 5, MAX_RECONNECT_DELAY)


async def wait_for_device(hikvision):
    """
    Espera hasta leer deviceInfo y nombres reales del portero para evitar entidades MQTT duplicadas
    y permitir recuperacion automatica si HA arranca antes que el portero o tras un 401 transitorio.
    """
    init_backoff = BASE_RECONNECT_DELAY
    init_auth_attempts = 0
    while True:
        try:
            return await load_device_and_doors_info(hikvision)
        except AUTH_ERRORS as err:
            wait_s = AUTH_BACKOFF_STEPS[min(init_auth_attempts, len(AUTH_BACKOFF_STEPS) - 1)]
            init_auth_attempts += 1
            log.error(
                "%s. Esperando %ss antes de reintentar arranque (evita bloqueo de cuenta y bucle del Supervisor).",
                describe_error(err),
                wait_s,
            )
            await asyncio.sleep(wait_s)
        except HikvisionError as err:
            init_auth_attempts = 0
            log.warning(
                "Portero no accesible durante el arranque (%s). Reintentando en %ss...",
                describe_error(err),
                init_backoff,
            )
            await asyncio.sleep(init_backoff)
            init_backoff = min(init_backoff + 5, MAX_RECONNECT_DELAY)


async def run_bridge():
    """Conecta con el portero y con el broker MQTT, y mantiene el puente hasta que se cancela."""
    overrides = BehaviourPatch(door_number=door_number_source())
    async with HikvisionClient(overrides=overrides) as hikvision:
        device = await wait_for_device(hikvision)

        client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=f"hikvision_isapi_{device_meta['serial_slug']}",
            userdata=(asyncio.get_running_loop(), device),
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
            run_in_background(run_periodic_resync(client, device))

        try:
            # Sincronizacion inicial inmediata por AcsEvent antes de abrir subscribeEvent
            await sync_all_doors_safe(client, device, reason="arranque")
            await run_subscribe_loop(client, device)
        finally:
            publish_availability(client, False)
            client.loop_stop()
            client.disconnect()


async def main():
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

    # Al detener el complemento se cancela el puente, que se cierra de forma ordenada
    bridge = asyncio.create_task(run_bridge())
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, bridge.cancel)
    try:
        await bridge
    except asyncio.CancelledError:
        log.info("Puente detenido correctamente.")


if __name__ == "__main__":
    asyncio.run(main())
