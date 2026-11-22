# Hikvision ISAPI Door Status MQTT (Home Assistant Add-on)

> **Status: Shared as-is / No active maintenance**
>
> This add-on was built to solve a specific need on a **Hikvision DS-KV6124-WBE1 (Firmware V3.9.0 build 250929)** and already covers our requirements. It is shared publicly in case it helps others with the same firmware limitations, **without any commitment to ongoing support, bug fixes, or feature requests**. Feel free to fork and adapt it to your needs under the MIT license.

## Why this add-on exists

On Hikvision intercoms running firmware V3.9.0, magnetic door contact inputs (`AIN1`/`AIN2`, minor events `25`/`26`) are not reported through the SDK or `httpHosts` webhooks, and `subscribeEvent` in `list` mode silently omits them.

This companion add-on solves it without continuous polling:
- **Real-time events (zero polling):** Keeps a lightweight ISAPI `/ISAPI/Event/notification/subscribeEvent` stream in `all` mode.
- **Exact startup/reconnect sync:** Paginates `/ISAPI/AccessControl/AcsEvent` to find the real latest `minor 25`/`26` per door.
- **Firmware V3.9.0 `doorNo: 1` bug workaround:** Verifies the true `doorNo` via a quick on-demand `AcsEvent` query (~50 ms) when an event arrives.
- **Session release watchdog:** Uses the measured `3 × heartbeat` release window (`heartbeat * 3 + 3 s`) to reconnect cleanly without hitting `Device hardware error`.
- **Seamless merge with `pergolafabio/Hikvision-Addons`:** With `device_identifier: auto`, it converts `<serialNumber>` to decimal ASCII so the new door sensors appear inside your existing intercom device in Home Assistant.

## Installation in Home Assistant

1. Go to **Settings → Add-ons → Add-on Store → ⋮ (top right) → Repositories**.
2. Add this repository URL: `https://github.com/emilianogetino/hikvision-isapi-bridge`
3. Reload the store, install **Hikvision ISAPI Puertas MQTT**, configure your intercom/MQTT credentials, and start it.
