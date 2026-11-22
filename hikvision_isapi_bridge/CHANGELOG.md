# Changelog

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
