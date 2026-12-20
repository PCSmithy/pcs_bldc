# Firmware specs

`fw~` requirements: STM32G4 firmware behavior, written in C/C++ on
FreeRTOS. Each spec needs at least one `impl` tag (in C/C++ source) and at
least one `test` tag (unit and/or SIL).

## Topics

Sub-folders are created when a topic gets its first spec.

- `architecture/` — task structure, ISR design, memory layout, build
  configuration
- `hal/` — hardware abstraction layer (hw-layer peripheral drivers: SPI,
  ADC, GPIO, DMA, timers, USB, op-amps, I2C, CORDIC, CRC, bootloader entry). Uses per-peripheral sub-topic
  IDs, e.g. `fw~hal_spi_001~1`, `fw~hal_i2c_001~1`, `fw~hal_adc_001~1`,
  `fw~hal_usb_001~1`, `fw~hal_opamp_001~1`
- `io/` — generic, domain-independent io-layer infrastructure drivers (device
  abstractions layered over HAL buses). Per-bus sub-topic IDs, e.g.
  `fw~io_i2c_001~1` (IO_i2c generic per-device I2C driver over HW_I2C),
  `fw~io_bridge_001~1` (IO_bridge 3-phase motor-bridge driver over HW_TIM)
- `pd/` — USB-PD sink status: register decode and runtime for the CYPD3177
  controller, e.g. `fw~pd_001~1` (lib_CYPD3177 decode library)
- `mc/` — motor control, e.g. `fw~mc_001~1` (dev_gateDriver STSPIN32G4
  gate-driver management), `fw~mc_006~1` (app_motorControl bridge
  enable gating), `fw~mc_015~1` (the PWM-synchronous commutation step), `fw~mc_013~1` / `fw~mc_014~1`
  (frame transforms, space-vector modulation), `fw~mc_019~1` (the
  per-cycle rotor angle), the six-step, sensored sinusoidal, and V/f
  methods, `fw~mc_022~1` / `fw~mc_023~1` / `fw~mc_024~1` (the
  field-oriented torque method, its current regulator and voltage limit,
  [[mc/foc]]), `fw~mc_025~1` (the field-oriented velocity method),
  `fw~mc_026~1` / `fw~mc_027~1` (the torque target, the setpoint rate
  limit), `fw~mc_028~1` (cogging-torque compensation), the position
  method `fw~mc_029~1` with `fw~mc_030~1` to `fw~mc_032~1` (the position
  setpoint, the move profile, the rotor position); also trajectory
  tracking
- `est/` — estimation. Per-area sub-topic IDs, e.g. `fw~est_encoder_001~1`
  (AS5048 magnetic encoder driver), `fw~est_rotor_001~1` (the rotor
  observer: angle, velocity, unmodelled torque, [[est/rotor]]); also the Kalman observer,
  sensorless observer, and parameter identification
- `obs/` — observability and on-device status indication. Per-area sub-topic
  IDs, e.g. `fw~obs_led_001~1` (SK6805 RGB LED string driver),
  `fw~obs_identity_*` (build identity), `fw~obs_status_001~1` (10 Hz status
  publication), `fw~obs_log_*` (printf log stream), `fw~obs_cpu_001~1`
  (per-task CPU time, [[obs/cpu-load]])
- `ui/` — on-device user-interface input drivers. Per-area sub-topic IDs, e.g.
  `fw~ui_switch_001~1` (dev_switch debounced button/switch driver)
- `conn/` — device↔app connectivity (the firmware side). Per-area sub-topic
  IDs: `fw~conn_serial_*` (IO_serial byte-stream transport over USB CDC),
  `fw~conn_proto_*` (protobuf schema + IO_COBSFrame framing),
  `fw~conn_server_*` (app_server request dispatch, the board command
  plane and motor rating report, bootloader entry request, link
  throughput test),
  `fw~conn_trace_*` (app_server trace services: PWM-cycle watch
  sampling and batched streaming, memory read/write, trace capability
  report)
- `ops/` — operation sequencing, e.g. `fw~ops_001~1` (app_sequencer, the
  host's timed setpoint sequence, [[ops/sequence-player]])
- `safety/` — fault state machine, protection thresholds, recovery
  paths

## Tagging conventions in firmware code

```c
// [impl->fw~foc_park_transform~1]
void foc_park_transform(...) { ... }
```

```c
// [test->fw~foc_park_transform~1]
TEST(foc, park_transform_matches_reference) { ... }
```

A single piece of code can carry multiple tags if it implements multiple
specs (rare; usually a sign you should split the code).
