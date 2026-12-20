---
status: draft
tags: [app, views]
---

# Update Firmware action

The action that writes the loaded ELF's firmware to the device, and the
dialog that runs the update.

See also: [[../conn/firmware-update]] (the update it starts),
[[../obs/access-gate]] (the gate it is offered beside).

### Update Firmware action
`app~views_029~1`

The app shall offer an Update Firmware action beside the control that
loads the ELF (`app~obs_001~1`), and beside the capabilities the
build-identity gate (`app~obs_002~1`) presents as unavailable, available
per the first matching row:

| Condition | Available |
|-----------|-----------|
| The loaded ELF holds no firmware image (`app~conn_005~1`), or no ELF is loaded | No |
| An update is running | No |
| A session is connected and the latest `Telemetry` reports `state` `DRIVE_STATE_ENABLED` | No |
| A session is connected | Yes |
| A bootloader device (`0483:DF11`) is present | Yes |
| Otherwise | No |

Acceptance:
- With the device's identity differing from the loaded ELF's, the action
  is offered beside the unavailable capabilities.
- Each row of the table gives its availability.
- A connected session with the drive reported faulted, or with no
  telemetry received, has the action available.

Covers:
- sys~conn_005~1

Needs: impl, test

### Update dialog
`app~views_030~1`

The Update Firmware action (`app~views_029~1`) shall open a dialog that
names the build identity of the image and, on the user's go-ahead, starts
the firmware update (`app~conn_006~1`), shows the step and the bytes
written of the image's size as the core reports them (`app~conn_007~1`),
and then shows the result per the table until dismissed.

| Result | Shown |
|--------|-------|
| `confirmed` | The identity the device reports |
| `written` | The image's identity |
| A cause | The cause |

Acceptance:
- Dismissing the dialog before the go-ahead starts no update.
- A failed update shows its cause; a confirmed one the identity the
  device reports.

Covers:
- sys~conn_005~1

Needs: impl, test
