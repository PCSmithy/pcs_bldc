# Bench record: firmware update over USB

Written by `tools/bench/firmware_update.py`; each run replaces it.

- Date: 2026-12-19
- Firmware identity: `0a248cde3089+db1109ee`, written over `32e241455cee+e97db450`
- Image: 101236 bytes
- Result: **pass**

| Check | Measured | Result |
|---|---|---|
| with the bridge enabled the entry request is refused | cause `bridge enabled` | pass |
| the identity is unchanged by the refused update | `32e241455cee+e97db450` | pass |
| after the entry request the device answers on USB as `0483:DF11` | opened after 8 ms | pass |
| the image is written and the bootloader leaves USB | 101236 of 101236 bytes | pass |
| after the write the device answers as the firmware's serial device | after 0.6 s | pass |
| the device reports the written build's identity | `0a248cde3089+db1109ee`, from `32e241455cee+e97db450` | pass |
