---
status: draft
tags: [app, conn]
---

# Firmware update

The core's firmware update: the loaded ELF's image written to the device
through its ROM bootloader, a USB DFU device (`0483:DF11`) the firmware
restarts into on the `EnterBootloaderRequest` of
[[../../firmware/conn/server]].

See also: [[session]], [[../views/firmware-update]] (the action that
starts it).

### Firmware image
`app~conn_005~1`

The core shall hold with the loaded ELF (`app~obs_001~1`) its firmware
image — the file's loadable segments whose load addresses lie in
`0x08000000`..`0x0801FFFF`, each at its load address, every other byte up
to the last such segment's end `0xFF` — and no image for a file with no
such segment.

Acceptance:
- An ELF whose initialized data loads in flash and runs in RAM yields an
  image holding that data at its load address.
- A gap between two segments reads `0xFF` in the image.
- A file with no loadable segment in the range holds no image.

Covers:
- sys~conn_005~1

Needs: impl, test

### Firmware update
`app~conn_006~1`

On the UI's request the core shall write the firmware image
(`app~conn_005~1`) to the device by the applicable steps of the table, in
order, and resolve with the first failing step's cause, with `confirmed`
after the Confirm step, or with `written` when the Confirm step does not
apply.

| Step | Applies | Action | Cause on failure |
|------|---------|--------|------------------|
| Entry | A session is connected (`app~conn_001~1`) | Send `EnterBootloaderRequest` and, on its acceptance, close the session | The `Response` `cause` (`app~conn_003~1`) |
| Bootloader | Always | Open USB device `0483:DF11`, waiting up to 10 s from the step's start for it to appear | `bootloader not found`; `bootloader not accessible` for a device present that does not open |
| Write | Always | Write the image over DfuSe from `0x08000000`, then command the bootloader to start it, the step complete when the device leaves USB | `write failed:` and the transfer's error text |
| Confirm | A serial port is selected (`app~conn_001~1`) | Wait up to 15 s from the step's start for the session to re-open and report the build identity loaded with the image (`sys~obs_003~1`) | `identity not confirmed` |

Acceptance:
- A rejected `EnterBootloaderRequest` resolves with the board's `cause`
  and opens no USB device.
- With no session, a `0483:DF11` device present and a port selected, the
  image is written with no `EnterBootloaderRequest` sent and the update
  resolves `confirmed` once the session re-opens with the image's
  identity.
- With no port selected the update resolves `written` after the Write
  step.
- A re-opened session reporting another identity, or none within 15 s,
  resolves with `identity not confirmed`.
- Each failure cause of the table resolves the update with that cause.

Covers:
- sys~conn_005~1

Needs: impl, test

### Update progress
`app~conn_007~1`

During a firmware update (`app~conn_006~1`) the core shall report to the
UI each step as it starts and, through the Write step, the count of image
bytes written.

Acceptance:
- An update that runs all four steps reports them in order, and the byte
  count reaches the image's size before the Confirm step is reported.

Covers:
- sys~conn_005~1

Needs: impl, test
