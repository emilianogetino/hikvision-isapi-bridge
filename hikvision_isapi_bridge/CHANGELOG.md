# Changelog

## 1.1.0
- ISAPI requests, the `subscribeEvent` stream and the `AcsEvent` searches now go through [aiohikvision](https://github.com/webysther/aio-hikvision) instead of `requests` and a parser of our own. Options, entities, MQTT topics and states stay the same.
- The bridge runs on asyncio, and the image on Python 3.13.

## 1.0.2
- Automatic recovery from transient `HTTP 401` errors (e.g. hung or rebooting intercom): replaced `sys.exit(1)` with safe progressive backoff (`60 s -> 180 s -> 300 s`), preventing Supervisor Watchdog crash-loops and permanent `error` state.
- Startup wait loop until `/ISAPI/System/deviceInfo` and real door names are read, avoiding duplicate MQTT Discovery entities with fallback identifiers if Home Assistant boots before the intercom.
- Safe logging of `HTTP 401` response snippets (without exposing credentials) and guarded background `AcsEvent` resync threads.

## 1.0.1
- Fixed `bytes`/`str` decoding issue on `subscribeEvent` multipart stream when firmware omits charset.
- Added `translations/es.yaml` and `translations/en.yaml` for inline configuration help in Home Assistant.
- Added `initial_state_if_no_history` option (`unknown`, `closed`, `open`) and renamed `icon` to `custom_icon`.
- Automatic cleanup of MQTT Discovery entries for removed doors (1..8).

## 1.0.0
- Initial release: real-time Hikvision ISAPI `subscribeEvent` + `AcsEvent` bridge to MQTT Discovery.
- Automatic device merging with `pergolafabio/Hikvision-Addons` via ASCII-encoded `serialNumber`.
- Automatic door name lookup (`/ISAPI/AccessControl/Door/param/{n}`) and `AcsEvent` pagination.
- Workaround for firmware V3.9.0 `doorNo: 1` bug via on-demand `AcsEvent` verification.
- Calibrated session release backoff (`heartbeat * 3 + 3`) and MQTT LWT availability.
