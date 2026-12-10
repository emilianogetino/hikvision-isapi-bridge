# Hikvision ISAPI Puertas MQTT

Complemento local para videoporteros Hikvision con firmware restrictivo (como `DS-KV6124-WBE1` con firmware `V3.9.0`) que no emiten los cambios de contacto de puerta (`AIN1` / `AIN2`) por SDK ni por `httpHosts`.

## Cómo funciona

1. **Tiempo real sin sondeos continuos:** Mantiene una única conexión ligera a `/ISAPI/Event/notification/subscribeEvent` en modo `all` con latido (`heartBeat`) configurable.
2. **Resincronización exacta (`AcsEvent`):** Al arrancar, al reconectar o cuando Home Assistant inicia (`homeassistant/status`), pagina `/ISAPI/AccessControl/AcsEvent` para localizar el último evento real de apertura (`minor: 25`) y cierre (`minor: 26`) de cada puerta configurada, sin importar cuántos eventos hayan ocurrido mientras HA estuvo apagado.
3. **Corrección del bug `doorNo: 1`:** En firmwares V3.9.0, `subscribeEvent` etiqueta como `doorNo: 1` incluso los eventos de la Puerta 2. Con `verify_door_via_acsevent: always`, cada evento recibido se contrasta en ~50 ms con `AcsEvent` para asignar la puerta correcta.
4. **Integración automática con `pergolafabio`:** Con `device_identifier: auto`, el complemento lee el número de serie en `/ISAPI/System/deviceInfo` y genera el mismo identificador ASCII decimal que el complemento de `pergolafabio`, añadiendo las nuevas entidades dentro del mismo dispositivo existente en Home Assistant.

## Parámetros principales

| Parámetro | Descripción |
| :--- | :--- |
| `doorbell_host` / `port` / `use_https` | IP, puerto (`80` o `443`) y protocolo del portero. |
| `doorbell_user` / `password` | Credenciales ISAPI (autenticación Digest). Si devuelve `401`, el complemento marca `offline` y aplica reintentos espaciados (`60 s → 180 s → 300 s`) para evitar bloquear la cuenta y recuperarse automáticamente cuando el portero vuelva a responder. |
| `mqtt_host` / `port` / `user` / `password` | Datos de tu broker Mosquitto. |
| `base_topic` / `discovery_prefix` | Prefijo de tópicos MQTT y prefijo de MQTT Discovery (`homeassistant`). |
| `device_identifier` | `auto` (acopla al dispositivo de `pergolafabio`), `standalone` (dispositivo separado) o ID manual. |
| `device_name` | `auto` lee el nombre configurado en el portero o usa uno personalizado. |
| `heartbeat_sec` | Intervalo de latido de `subscribeEvent` (`1`–`30` s). Valor recomendado: `5`. |
| `reconnect_delay_sec` | Espera antes de reconectar tras un corte. `0` usa la fórmula automática `heartbeat × 3 + 3` (`18 s` con latido de `5 s`) para evitar `Device hardware error`. |
| `resync_interval_sec` | Resincronización periódica de respaldo en segundos (`0` = desactivada). |
| `verify_door_via_acsevent` | `always` (recomendado en multipuerta), `auto` o `never`. |

## Configuración de puertas (`doors`)

Puedes añadir tantas entradas como puertas tenga tu portero (`1..8`):

* `door_no`: Número de puerta (`1` = `AIN1`/`Output1`, `2` = `AIN2`/`Output2`).
* `name`: Usa `auto` para leer automáticamente el nombre configurado en el portero (`/ISAPI/AccessControl/Door/param/{door_no}`).
* `enable_door_sensor`: Crea el sensor binario de contacto magnético (`minor 25/26`).
* `invert_logic`: Ponlo en `true` si tu imán queda invertido (abierto/cerrado al revés).
* `device_class` e `icon`: Clase de entidad (`door`, `garage_door`, `opening`, etc.) e icono MDI opcional (p. ej. `mdi:gate`).
* `enable_lock_sensor`: Crea un sensor binario del relé de cerradura (`minor 21/22`).
* `enable_exception_sensor`: Crea un sensor de alerta (`minor 92/216`, se limpia al cerrar la puerta o tras `exception_reset_sec`).
