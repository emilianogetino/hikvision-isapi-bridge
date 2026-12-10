# Hikvision ISAPI Door Status MQTT (Home Assistant Add-on)

> **Status: Shared as-is / No active maintenance**
>
> This add-on was built to solve a specific need on a **Hikvision DS-KV6124-WBE1 (Firmware V3.9.0 build 250929)** and already covers our requirements. It is shared publicly in case it helps others with the same firmware limitations, **without any commitment to ongoing support, bug fixes, or feature requests**. Feel free to fork and adapt it to your needs under the MIT license.

## Why this add-on exists

On Hikvision intercoms running restrictive firmware such as **V3.9.0**, magnetic door contact inputs (`AIN1`/`AIN2`, minor events `25`/`26`) are not reported through the SDK or `httpHosts` webhooks, and `subscribeEvent` in `list` mode silently omits them.

This companion add-on solves it without continuous polling:

- **Real-time events (zero polling):** Keeps a lightweight ISAPI `/ISAPI/Event/notification/subscribeEvent` stream in `all` mode with configurable `heartBeat`.
- **Exact startup & reconnect sync:** Paginates `/ISAPI/AccessControl/AcsEvent` to find the real latest `minor 25`/`26` (and `21`/`22` for lock) per configured door, even if events happened while Home Assistant was offline.
- **Startup hardware wait loop:** Waits for `/ISAPI/System/deviceInfo` and door names before publishing MQTT Discovery so Home Assistant does not end up with duplicate fallback entities if it boots faster than the intercom.
- **Firmware V3.9.0 `doorNo: 1` bug workaround:** Verifies the true `doorNo` via a quick on-demand `AcsEvent` query (~50 ms) when an event arrives.
- **Session release watchdog & safe `401` backoff:** Uses the measured `3 × heartbeat` release window (`heartbeat * 3 + 3 s`) to reconnect cleanly without hitting `Device hardware error`, and applies spaced retries (`60 s → 180 s → 300 s`) on transient `HTTP 401` responses so the Supervisor Watchdog does not enter a crash-loop or lock the intercom account.
- **Seamless merge with `pergolafabio/Hikvision-Addons`:** With `device_identifier: auto`, it converts `<serialNumber>` to decimal ASCII so the new door sensors appear inside your existing intercom device in Home Assistant.

---

## Prerequisites

Before installing, make sure you have:

1. **Home Assistant OS** or **Home Assistant Supervised** (with access to the Add-on Store or `/addons`).
2. A running **MQTT broker** (e.g., the official **Mosquitto broker** add-on) and the **MQTT integration** enabled in Home Assistant.
3. A **Hikvision intercom** reachable on your LAN over HTTP/HTTPS with **ISAPI** and **HTTP Digest authentication** enabled.
4. *(Optional)* **`pergolafabio/Hikvision-Addons`** already configured if you want `device_identifier: auto` to attach the new binary sensors to your existing intercom device.

---

## Installation in Home Assistant

### Option A: Add-on Repository (Recommended)

[![Open your Home Assistant instance and show the add add-on repository dialog with a specific repository URL pre-filled.](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Femilianogetino%2Fhikvision-isapi-bridge)

Or manually in the Home Assistant UI:

1. Go to **Settings → Add-ons → Add-on Store → `⋮` (top right) → Repositories**.
2. Add this repository URL:
   ```text
   https://github.com/emilianogetino/hikvision-isapi-bridge
   ```
3. Close the dialog, click **`⋮` → Check for updates** (or reload the store).
4. Install **Hikvision ISAPI Puertas MQTT**.
5. Open the **Configuration** tab, set your intercom IP/credentials and MQTT broker details, and **Save**.
6. Go back to **Info**, enable **Start on boot** and **Watchdog**, and click **Start**.
7. Check the **Log** tab to confirm `Stream subscribeEvent activo (primer heartBeat recibido)` and MQTT Discovery publication.

### Option B: Local Add-on

1. Copy the [`hikvision_isapi_bridge`](hikvision_isapi_bridge) folder into `/addons/hikvision_isapi_bridge` on your Home Assistant host.
2. Go to **Settings → Add-ons → Add-on Store → `⋮` → Check for updates**.
3. Scroll to **Local add-ons**, install **Hikvision ISAPI Puertas MQTT**, configure it, and start it.

---

## Configuration

Example YAML configuration (under the add-on **Configuration → Edit in YAML**):

```yaml
doorbell_host: "192.168.1.100"
doorbell_port: 80
doorbell_use_https: false
doorbell_user: "admin"
doorbell_password: "YOUR_INTERCOM_PASSWORD"

mqtt_host: "core-mosquitto"
mqtt_port: 1883
mqtt_user: "YOUR_MQTT_USER"
mqtt_password: "YOUR_MQTT_PASSWORD"
base_topic: "hikvision_isapi"
discovery_prefix: "homeassistant"

device_identifier: "auto"
device_name: "auto"

heartbeat_sec: 5
reconnect_delay_sec: 0
max_reconnect_delay_sec: 60
resync_interval_sec: 0
verify_door_via_acsevent: "always"
exception_reset_sec: 30
log_level: "info"

doors:
  - door_no: 1
    name: "auto"
    enable_door_sensor: true
    invert_logic: false
    device_class: "door"
    icon: ""
    enable_lock_sensor: false
    enable_exception_sensor: false
  - door_no: 2
    name: "auto"
    enable_door_sensor: true
    invert_logic: false
    device_class: "garage_door"
    icon: "mdi:gate"
    enable_lock_sensor: true
    enable_exception_sensor: false
```

### Main Options

| Option | Default | Description |
| :--- | :--- | :--- |
| `doorbell_host` / `port` / `use_https` | `192.168.1.100` / `80` / `false` | Intercom IP/host, ISAPI port (`80` or `443`), and HTTPS toggle. |
| `doorbell_user` / `password` | `admin` / `""` | ISAPI credentials (HTTP Digest auth). |
| `mqtt_host` / `port` / `user` / `password` | `core-mosquitto` / `1883` | MQTT broker connection details (leave user/password empty if anonymous). |
| `base_topic` / `discovery_prefix` | `hikvision_isapi` / `homeassistant` | MQTT topic prefix and Home Assistant MQTT Discovery prefix. |
| `device_identifier` | `auto` | `auto` merges into `pergolafabio`'s device (decimal ASCII `serialNumber`); `standalone` creates a separate device; or enter a custom ID. |
| `device_name` | `auto` | `auto` reads `<deviceName>` from ISAPI or uses your custom name. |
| `heartbeat_sec` | `5` | `subscribeEvent` heartBeat interval (`1`–`30` s). Recommended: `5`. |
| `reconnect_delay_sec` | `0` | Delay before reconnecting after a drop. `0` uses `heartbeat_sec × 3 + 3` (`18` s at `5` s heartbeat) so the firmware releases the previous session cleanly. |
| `max_reconnect_delay_sec` | `60` | Upper bound for progressive reconnect backoff (`10`–`600` s). |
| `resync_interval_sec` | `0` | Optional periodic `AcsEvent` backup resync (`0` = disabled; syncs on startup, reconnect, and HA boot). |
| `verify_door_via_acsevent` | `always` | `always` (recommended for multi-door on V3.9.0), `auto`, or `never`. |
| `exception_reset_sec` | `30` | Seconds before auto-clearing exception alerts (`92`/`216`) if no close event arrives (`0` = clear only on close). |
| `log_level` | `info` | `debug`, `info`, `warning`, or `error`. |

### `doors` List Options (up to `door_no` `1..8`)

- `door_no`: Door index on the intercom (`1` = `AIN1`/`Output1`, `2` = `AIN2`/`Output2`).
- `name`: Set `auto` (or empty) to read `<doorName>` from `/ISAPI/AccessControl/Door/param/{door_no}`.
- `enable_door_sensor`: Creates a magnetic contact `binary_sensor` (`minor 25` open / `26` closed).
- `invert_logic`: Set `true` if your magnetic contact is normally open/closed the opposite way.
- `device_class` & `icon`: Home Assistant `device_class` (`door`, `garage_door`, `opening`, `window`, etc.) and optional MDI icon (leave `""` to keep dynamic `device_class` icons).
- `enable_lock_sensor`: Creates a read-only `binary_sensor` (`device_class: lock`) from relay events (`minor 21` unlocked / `22` locked).
- `enable_exception_sensor`: Creates a `problem` `binary_sensor` for anomaly events (`minor 92`/`216`).

---

## Entities & MQTT Topics

- **Availability (LWT & runtime):** `<base_topic>/status` (`online` / `offline`, retained).
- **Entity states:** `<base_topic>/door_<n>/<contact|lock|exception>/state` (`ON` / `OFF`, retained).
- **Entity JSON attributes:** `<base_topic>/door_<n>/<contact|lock|exception>/attributes` containing `door_no`, `door_name`, `last_minor`, `last_event_time`, and `source` (`subscribeEvent`, `AcsEvent:...`, etc.).

---

## Troubleshooting

- **Transient `HTTP 401` or intercom rebooting:** The bridge marks `<base_topic>/status` as `offline` and waits with spaced backoff (`60 s → 180 s → 300 s`) instead of crashing. Once the intercom recovers (or credentials are corrected and the add-on restarted), it reconnects and resyncs `AcsEvent` automatically.
- **`Device hardware error` on reconnect:** Keep `heartbeat_sec: 5` and `reconnect_delay_sec: 0` (which waits `18 s`) so the Hikvision firmware finishes releasing the previous `subscribeEvent` socket.
- **Wrong door triggered on multi-door setups:** Keep `verify_door_via_acsevent: "always"`.
- **More details:** See [`hikvision_isapi_bridge/DOCS.md`](hikvision_isapi_bridge/DOCS.md) (Spanish in-app documentation) and [`hikvision_isapi_bridge/CHANGELOG.md`](hikvision_isapi_bridge/CHANGELOG.md).
