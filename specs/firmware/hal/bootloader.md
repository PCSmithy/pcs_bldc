---
status: draft
tags: [firmware, hal, bootloader, driver]
---

# Bootloader hardware abstraction layer

The `HW_bootloader` driver is the hw-layer path into the MCU's ROM system
bootloader, which serves USB DFU. The sim holds the marker in driver
state, records the reset, and returns from both calls.

See also: [[../../system/conn/firmware-update]] (sys~conn_005~1), [[server]]
(fw~conn_server_009~1, the request that asks for entry).

## Bootloader entry

### Entry request
`fw~hal_bootloader_001~1`

On an entry request the driver shall set an entry marker that holds its
value through a system reset, then reset the MCU.

Acceptance:
- In the sim, an entry request leaves the marker set and one reset
  recorded.

Covers:
- sys~conn_005~1

Needs: impl, test

### Bootloader start at reset
`fw~hal_bootloader_002~1`

At startup the driver shall act on the entry marker per:

| Marker | Action |
|--------|--------|
| Set | Clear it, then start the ROM system bootloader from the MCU's reset configuration of clocks and peripherals |
| Clear | Return |

Acceptance:
- After an entry request (`fw~hal_bootloader_001~1`) the ROM bootloader
  is running: the device answers on USB as DFU device `0483:DF11`.
- The next reset starts the firmware.
- A reset with no entry request before it starts the firmware.

Covers:
- sys~conn_005~1

Needs: impl, test

### Firmware start from the bootloader
`fw~hal_bootloader_003~1`

At a startup that no reset preceded, the driver shall reset the MCU.

Acceptance:
- After the ROM bootloader writes an image and leaves, the device answers
  on USB as the firmware's serial device.

Covers:
- sys~conn_005~1

Needs: impl, test
