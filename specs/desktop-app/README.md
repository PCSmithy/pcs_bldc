# Desktop app specs

`app~` requirements: the Rust + webview desktop app (`sw/gui/`) for
observing, commanding, and configuring the device. Each spec needs at
least one `impl` tag (in Rust or `.js` source) and at least one `test` tag (unit
and/or integration, in `.rs` or the playwright suite's `.py`).

## Topics

Sub-folders are created when a topic gets its first spec.

- `arch/` — process split and state ownership ([[core-ownership]]:
  device and firmware state live in the native core;
  [[session-restore]]: the saved port/ELF/watch-list context)
- `conn/` — device session and protocol client ([[session]]), framing
  + envelope codec ([[wire]]), the board command plane ([[conn/command]]),
  firmware update over USB DFU ([[conn/firmware-update]])
- `obs/` — the acquisition model: ELF/DWARF signal selection
  ([[signal-picker]]), the build-identity gate ([[access-gate]]), the
  trace client and Samples demultiplexer ([[trace-client]])
- `views/` — presentation surfaces: [[live-plot]] (plot, axes, trace
  appearance, decimation), [[telemetry]], [[log]], [[workspace]],
  [[cursor]] (cursor, pointed trace, comparison anchor + deltas),
  [[table]], [[timeline]], [[watch-panel]], [[cpu-load]], [[render-budget]]
  (rendering performance floor), [[value-rendering]] (the surfaces'
  shared value formatting), [[views/command]] and [[sequence]] (the board
  command plane's widgets), [[export]] (capture export), and [[views/firmware-update]] (the
  Update Firmware action and its dialog)

Convention: `obs/` holds acquisition and access — what bytes mean and
when capabilities are available; `views/` holds presentation surfaces —
what the user sees.

## Tagging conventions in Rust code

```rust
// [impl->app~conn_001~1]
fn open_session(port: &str) -> Result<Session> { ... }
```

```rust
// [test->app~conn_001~1]
#[test]
fn session_reopens_after_port_returns() { ... }
```

A single piece of code can carry multiple tags if it implements multiple
specs (rare; usually a sign you should split the module).
