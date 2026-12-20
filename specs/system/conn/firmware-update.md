---
status: draft
tags: [system, conn]
---

# Firmware update over USB

### Firmware update over USB
`sys~conn_005~1`

The desktop app shall replace the firmware image of a connected device
whose bridge is disabled, over the device's USB port alone, and confirm
that the device then reports the build identity (`sys~obs_003~1`) of the
image written.

Acceptance:

- On a device connected by USB only, an update between builds of
  differing source completes with the app confirming the new build's
  identity.
- With the bridge enabled the update is refused (`sys~conn_003~1`) and
  the device's reported identity is unchanged.

See also: [[request-acknowledgement]]

Covers:

- (project goal: README.md, "Reference-quality embedded software
  development".)
- (project goal: README.md, "Modeling, simulation, and observability
  infrastructure" — live inspection, command, and tuning via the desktop
  visualizer / control app.)

Needs: fw, app, test
