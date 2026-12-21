"""Playwright suite for the cockpit's views specs, run against dist/ over
file:// with the browser devmock (no board, no Tauri).

Run:  .venv/Scripts/python sw/gui/tests/test_views.py
"""

import json
import math
import os
import sys
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright

# ES modules are CORS-blocked over file://, so serve dist/ on localhost.
DIST_DIR = Path(__file__).resolve().parent.parent / "dist"
# Threading: Chromium opens speculative connections that send nothing for a
# while; a single-threaded server blocks in one of those and every module
# fetch queues behind it past the boot wait (seen on the Windows CI runner).
_server = ThreadingHTTPServer(
    ("127.0.0.1", 0),
    partial(SimpleHTTPRequestHandler, directory=str(DIST_DIR)),
)
threading.Thread(target=_server.serve_forever, daemon=True).start()
URL = f"http://127.0.0.1:{_server.server_port}/index.html?state=matched"

FAILURES = []


def check(name, cond, detail=""):
    status = "ok" if cond else "FAIL"
    print(f"  [{status}] {name}{'' if cond else '  — ' + str(detail)}")
    if not cond:
        FAILURES.append(name)


def boot(page):
    page.goto(URL)
    page.wait_for_function("() => window.__cockpit !== undefined")
    # Load the (mock) ELF so the gate opens, then pull the signal list.
    page.evaluate("() => __cockpit.api.loadElf('mock.elf')")
    page.evaluate("() => __cockpit.api.listSignals('')")
    page.wait_for_function("() => __cockpit.store.gate === 'matched'")


def add_plot_with(page, paths, period=20):
    """Watch `paths` at `period` PWM cycles (1 | 20 | 200), plot them on a
    fresh widget, return the widget id."""
    for p in paths:
        page.evaluate(f"() => __cockpit.addWatch({p!r}, {period})")
    wid = page.evaluate(
        "(paths) => { const w = __cockpit.addWidget({ type: 'plot', signals: [] });"
        "  for (const p of paths) w.addSignal(p); return w.cfg.id; }",
        paths,
    )
    # Commit is debounced 600 ms; then the mock streams 50 ms batches.
    page.wait_for_function(
        "() => __cockpit.store.traceStatus && __cockpit.store.traceStatus.link_rate_bytes_per_s > 0",
        timeout=5000,
    )
    return wid


def wait_for_samples(page, path, min_points=50):
    page.wait_for_function(
        f"() => (__cockpit.histories.get({path!r})?.ticks.length || 0) >= {min_points}",
        timeout=8000,
    )


def fresh_boot(page):
    """Wipe persistence, then a full boot — each bench batch starts clean."""
    page.evaluate("() => localStorage.clear()")
    boot(page)


def restart(page, load_elf=False, wait_js=None, timeout=5000):
    """Reload and wait for the app shell; optionally reload the (mock) ELF
    and wait for a page condition (widget counts, the gate) to hold."""
    page.reload()
    page.wait_for_function("() => window.__cockpit !== undefined")
    if load_elf:
        page.evaluate("() => __cockpit.api.loadElf('mock.elf')")
    if wait_js:
        page.wait_for_function(wait_js, timeout=timeout)


def widget_eval(page, wid, expr, arg=None):
    """Evaluate `expr` as (w, arg) => ... against the widget with id `wid`."""
    return page.evaluate(
        "([id, arg]) => { let w = null; __cockpit.forEachWidget(x => { if (x.cfg.id === id) w = x; });"
        f" return ({expr})(w, arg); }}",
        [wid, arg],
    )


def drop_signal(page, path, widget_id=None, at=None):
    """Dispatch the picker's drag payload: onto the widget `widget_id` (the
    join path) or onto the workspace at workspace-relative `at` (create)."""
    page.evaluate(
        """([path, wid, at]) => {
          const dt = new DataTransfer();
          dt.setData('text/x-signal', path);
          const ws = document.querySelector('.workspace');
          const el = wid ? document.querySelector(`[data-widget-id="${wid}"]`) : ws;
          const opts = { dataTransfer: dt, bubbles: true };
          if (at) {
            const r = ws.getBoundingClientRect();
            opts.clientX = r.left + at[0];
            opts.clientY = r.top + at[1];
          }
          el.dispatchEvent(new DragEvent('dragover', opts));
          el.dispatchEvent(new DragEvent('drop', opts));
        }""",
        [path, widget_id, at],
    )


def widget_cfgs(page, fields):
    """Per-widget cfg projection in widgets-array order (specials: 'z' reads
    the element's z-index; absent cfg fields read null)."""
    return page.evaluate(
        "(fs) => { const g = []; __cockpit.forEachWidget(w => {"
        " const o = { id: w.cfg.id };"
        " for (const f of fs) o[f] = f === 'z' ? w.el.style.zIndex : (w.cfg[f] ?? null);"
        " g.push(o); }); return g; }",
        fields,
    )


# A cursor write coalesces into a rAF still in flight from the previous
# one, so its notify — and the synchronous re-render that rides on it —
# can land a frame after the call returns. Await this before reading the
# marks back out of the DOM.
SETTLE_CURSOR_JS = (
    "await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));"
)

# Nearest sample-y of `p` around window-time `t` (px space) — the shared
# probe idiom for placing real-mouse targets on a rendered trace.
NEAREST_Y_JS = (
    "const nearestY = (w, p, t, rect) => {"
    " const [txs, tys] = w.renderedTables().get(p);"
    " let bi = -1, bd = 1e18;"
    " for (let i = 0; i < txs.length; i++) {"
    "   if (tys[i] == null) continue;"
    "   const d = Math.abs(txs[i] - t);"
    "   if (d < bd) { bd = d; bi = i; }"
    " }"
    " return bi < 0 ? null : w.yPxOf(tys[bi], w.sideOf(p), rect.height);"
    " };"
)

# Devmock signal paths shared across batches.
VEL_M = "app_motorControl_data.channels[0].velocityMeasured_radPerSec"
VEL_S = "app_motorControl_data.channels[0].velocitySetpoint_radPerSec"
ENUM_S = "IO_AS5048_data.channels[0].status"
U32_S = "task1msRuns"


# The window fractions a probe sweeps. Dense, because the devmock's two
# velocity sinusoids have near-equal periods and beat in and out of
# coincidence: the fractions that clear the separation rule survive as
# bands a few px wide that drift with the beat, and a handful of fixed
# fractions lands between them often enough to flake. Capped below 0.7,
# where the anchor gestures' zoom-past-the-anchor selectRange runs out of
# the 30 %-of-window headroom it needs to its right and the paused-span
# clamp leaves the vertical line on-canvas instead of off it.
PROBE_FRACS = tuple(round(0.05 + 0.0025 * i, 4) for i in range(241))


def probe_targets_on(page, wid, path, fracs):
    """Every real-mouse point 6 px under `path`'s trace at one of `fracs`
    on widget `wid` where every other trace is at least 22 px away (the
    pointed rule must resolve to `path`), widest separation first."""
    return widget_eval(
        page, wid,
        """(w, [path, fracs]) => {
          w.el.scrollIntoView({ block: 'center' });
          w.refresh();
          const canvas = w.el.querySelector('.plot-canvas');
          const rect = canvas.getBoundingClientRect();
          """ + NEAREST_Y_JS + """
          const out = [];
          for (const frac of fracs) {
            const px = rect.width * frac;
            const t = w.tickAtPx(px, rect.width);
            const yOf = (p) => nearestY(w, p, t, rect);
            const yT = yOf(path);
            if (yT === null) continue;
            let sep = rect.height;
            for (const p of w.cfg.signals) {
              if (p === path) continue;
              const y = yOf(p);
              if (y !== null) sep = Math.min(sep, Math.abs(y - yT));
            }
            if (sep < 22) continue;
            const cy = Math.min(rect.height - 3, Math.max(3, yT + 6));
            const at = [rect.left + px, rect.top + cy];
            if (document.elementFromPoint(...at)?.closest('.plot-canvas') !== canvas) continue;
            // The exact resolver the click will run: only a target the
            // pointed rule already resolves to `path` is a valid probe
            // (nearest-sample y and interpolated y can diverge).
            if (w.computePointed(at[0], at[1], canvas) !== path) continue;
            out.push({ at, clickTick: t, sep });
          }
          out.sort((a, b) => b.sep - a.sep);
          return out;
        }""",
        [path, list(fracs)],
    )


def find_target_on(page, wid, path):
    # One dense pass, keeping the widest-separation hit: the plot is paused
    # while probing, so its geometry is frozen and a repeat sweep can only
    # see what this one already saw.
    hits = probe_targets_on(page, wid, path, PROBE_FRACS)
    return hits[0] if hits else None


def require_target_on(page, wid, path, label):
    # check() + never-None: exhausting the retry sweep fails the probe
    # check but returns a harmless fallback (a workspace-center click
    # that points no trace), so dependent checks fail on their own
    # terms instead of a NoneType subscript aborting the whole suite.
    tgt = find_target_on(page, wid, path)
    check(label, tgt is not None, tgt)
    if tgt is None:
        ws = page.evaluate(
            "() => { const r = document.querySelector('.workspace').getBoundingClientRect();"
            " return [r.x + r.width / 2, r.y + r.height / 2]; }"
        )
        return {"at": tuple(ws), "clickTick": -(10**9)}
    return tgt


def far_target_on(page, wid):
    """A canvas point far (40 px+) from every trace on `wid` — where the
    pointed rule resolves to nothing — or None."""
    return widget_eval(
        page, wid,
        """(w) => {
          w.el.scrollIntoView({ block: 'center' });
          w.refresh();
          const canvas = w.el.querySelector('.plot-canvas');
          const rect = canvas.getBoundingClientRect();
          """ + NEAREST_Y_JS + """
          for (const frac of [0.5, 0.3, 0.7, 0.4, 0.6]) {
            const px = rect.width * frac;
            const t = w.tickAtPx(px, rect.width);
            const ys = w.cfg.signals.map(p => nearestY(w, p, t, rect)).filter(v => v !== null);
            if (!ys.length) continue;
            let best = null, bestD = -1;
            for (let y = 4; y < rect.height - 4; y += 4) {
              const d = Math.min(...ys.map(v => Math.abs(y - v)));
              if (d > bestD) { bestD = d; best = y; }
            }
            if (bestD < 50) continue;
            const at = [rect.left + px, rect.top + best];
            if (document.elementFromPoint(...at)?.closest('.plot-canvas') !== canvas) continue;
            if (w.computePointed(at[0], at[1], canvas) !== null) continue;
            return at;
          }
          return null;
        }""",
    )


def run(page):
    print("suite: views")

    boot(page)

    # ── [test->app~views_002~1] telemetry cell shows the latest value ──
    page.wait_for_function("() => __cockpit.store.telemetry !== null")
    vbus = page.locator(".telemetry-strip").inner_text()
    check("views_002 telemetry renders vbus", "19.8" in vbus, vbus[:120])

    # ── [test->app~views_003~1] log lines render in order; chunks assemble
    #    at newline boundaries ──
    page.wait_for_function(
        "() => document.querySelectorAll('.log-lines > div').length >= 3", timeout=8000
    )
    seq = page.evaluate(
        """() => {
          const texts = [...document.querySelectorAll('.log-lines > div')]
            .map(e => e.textContent.slice(e.querySelector('.log-ts').textContent.length));
          const cycle = [
            'heartbeat 184s up, server 184000 runs',
            'watch list installed: 14 entries, r=968000 B/s',
            'heartbeat 185s up, server 185000 runs',
          ];
          const start = cycle.indexOf(texts[0]);
          const ordered = start >= 0
            && texts.every((t, i) => t === cycle[(start + i) % cycle.length]);
          return { ordered, texts: texts.slice(0, 4) };
        }"""
    )
    check("views_003 log lines render in emission order", seq["ordered"], seq)
    # Split delivery through the same seam the backend feeds (notify('log')):
    # a partial chunk holds until its newline arrives, then appends ONE line.
    n0 = page.evaluate("() => document.querySelectorAll('.log-lines > div').length")
    page.evaluate("() => __cockpit.notify('log', 'split hea')")
    page.evaluate("() => __cockpit.notify('log', 'd + tail\\n')")
    added = page.evaluate(
        f"""() => [...document.querySelectorAll('.log-lines > div')].slice({n0})
          .map(e => e.textContent.slice(e.querySelector('.log-ts').textContent.length))"""
    )
    check(
        "views_003 a split chunk assembles into one appended line",
        ("split head + tail" in added)
        and not any(a.startswith("split hea") and a != "split head + tail" for a in added),
        added,
    )

    # ── [test->app~views_004~1] drop-on-empty creates a plot widget ──
    drop_signal(page, "task1msRuns", at=(200, 100))
    check(
        "views_004 drop creates plot widget",
        page.locator(".plot-widget").count() == 1
        and page.evaluate("() => __cockpit.store.watched.has('task1msRuns')"),
    )
    # The first drop was dispatched at workspace-relative (200, 100); the
    # RENDERED top-left must sit at that point snapped into CANVAS
    # coordinates (the canvas origin sits below the timeline bar that
    # appears with it).
    placed = page.evaluate(
        """() => { const g = document.querySelector('.widget-grid');
          const gr = g.getBoundingClientRect();
          const ws = document.querySelector('.workspace').getBoundingClientRect();
          const wr = document.querySelector('.widget').getBoundingClientRect();
          const snap = (v) => Math.round(v / 50) * 50;
          let c = null; __cockpit.forEachWidget(w => c = w.cfg);
          return {
            rendered: { x: wr.left - gr.left + g.scrollLeft, y: wr.top - gr.top + g.scrollTop },
            expected: { x: snap(200 - (gr.left - ws.left)), y: snap(100 - (gr.top - ws.top)) },
            cfg: { x: c.x, y: c.y, w: c.w, h: c.h } }; }"""
    )
    check(
        "views_004 drop lands the widget at the snapped drop point",
        placed["rendered"] == placed["expected"]
        and placed["cfg"]["x"] == placed["expected"]["x"]
        and placed["cfg"]["y"] == placed["expected"]["y"]
        and all(v % 50 == 0 for v in placed["cfg"].values()),
        placed,
    )

    # Two plots for the shared-cursor assertions.
    add_plot_with(page, [VEL_M], 20)
    wait_for_samples(page, "task1msRuns")
    wait_for_samples(page, VEL_M)

    # ── [test->app~views_001~1] traces render; a sample-time gap breaks them ──
    # Rendering follows the samples by a frame or more (a runner busy with a
    # backfill can hold that frame for seconds): wait for the tables, not
    # just the histories.
    plots_ready_js = (
        "() => { let n = 0; __cockpit.forEachWidget(w => {"
        "  if (w.renderedTables && [...w.renderedTables().values()].some(([xs]) => xs.length > 40)) n++; });"
        " return n; }"
    )
    try:
        page.wait_for_function(f"() => ({plots_ready_js})() === 2", timeout=60000)
    except Exception:
        pass
    plot_ready = page.evaluate(plots_ready_js)
    check("views_001 both plots hold trace data", plot_ready == 2, plot_ready)
    # Wait past a mock gap window (every 5 s), then assert: an explicit null
    # marker in the plot data (the line break) AND an accent gap-ribbon span.
    page.wait_for_function(
        "() => __cockpit.histories.get('task1msRuns')?.gaps.length >= 1", timeout=9000
    )
    has_null = page.evaluate(
        """() => { let found = false, drew = true;
          __cockpit.forEachWidget(w => { if (!w.renderedTables) return;
            if (!(w.gl && w.gl.drawCount > 0)) drew = false;
            for (const [, ys] of w.renderedTables().values())
              if (ys.some(v => v === null)) found = true; });
          return { found, drew }; }"""
    )
    check(
        "views_001 gap yields a broken trace (explicit null, actually drawn)",
        has_null["found"] and has_null["drew"],
        has_null,
    )
    check("views_001 gap ribbon span shown", page.locator(".gap-span").count() >= 1)

    # ── [test->app~views_005~1] one shared cursor across every plot ──
    newest = page.evaluate("() => __cockpit.histories.get('task1msRuns').newestTick()")
    # The device staggers its period groups, so a signal's ticks sit on its own
    # 0.05 ms grid, never on whole milliseconds: take a tick the signal really
    # has rather than an arithmetic one.
    cursor_tick = page.evaluate(
        "() => { const h = __cockpit.histories.get('task1msRuns');"
        " return h.tickAtOrBefore(h.newestTick() - 1000); }"
    )
    # The readout re-renders on a rAF-coalesced notify: settle before reading
    # it (a slow runner otherwise reads the previous tick's text).
    page.evaluate(f"async () => {{ __cockpit.setCursorTick({cursor_tick}); {SETTLE_CURSOR_JS} }}")
    visible_lines = page.eval_on_selector_all(
        ".plot-widget .cursor-line", "els => els.filter(e => !e.hidden).length"
    )
    check("views_005 cursor line on every plot", visible_lines == 2, visible_lines)
    readout = page.locator(".plot-widget .cursor-readout").first.inner_text()
    # As the readout writes it: grouped thousands, trailing zeros trimmed.
    tick_txt = (
        f"{cursor_tick:,.2f}".rstrip("0").rstrip(".") if cursor_tick % 1
        else f"{cursor_tick:,.0f}"
    ).replace(",", " ")
    check("views_005 readout carries the time", tick_txt in readout, (tick_txt, readout[:80]))
    # An in-gap tick reads "no sample" (mock gap: t % 5000 in [4880, 5000)).
    gap_tick = (newest // 5000) * 5000 - 60
    page.evaluate(f"async () => {{ __cockpit.setCursorTick({gap_tick}); {SETTLE_CURSOR_JS} }}")
    readout = page.locator(".plot-widget .cursor-readout").first.inner_text()
    check("views_005 in-gap tick reads 'no sample'", "no sample" in readout, readout[:80])
    # Pointer-leave clears every mark — views_005 asks that they clear, not
    # that they clear in the same turn.
    page.evaluate("async () => { __cockpit.clearCursor(); " + SETTLE_CURSOR_JS + " }")
    visible_lines = page.eval_on_selector_all(
        ".plot-widget .cursor-line", "els => els.filter(e => !e.hidden).length"
    )
    check("views_005 leaving clears every mark", visible_lines == 0, visible_lines)

    # ── [test->app~views_005~1] pointing lands on the nearest sample among the
    # plot's signals, so a one-cycle signal's every sample is reachable ──
    page.evaluate("() => __cockpit.timeline.pause()")  # a still window: pointer time is comparable
    # The hovered canvas and the expectation must be the SAME widget: take
    # the point to hover from the widget the expectation is derived from.
    hover = page.evaluate(
        """() => {
          let w0 = null;
          __cockpit.forEachWidget((w) => { if (!w0 && w.cfg.type === 'plot') w0 = w; });
          window.__pointWid = w0.cfg.id;
          const r = w0._els.canvas.getBoundingClientRect();
          return { x: r.left + r.width * 0.4, y: r.top + r.height / 2 };
        }"""
    )
    page.mouse.move(hover["x"], hover["y"])
    snap = page.evaluate(
        """() => {
          const tick = __cockpit.cursor.tick;
          let w0 = null;
          __cockpit.forEachWidget((w) => { if (w.cfg.id === window.__pointWid) w0 = w; });
          const rect = w0._els.canvas.getBoundingClientRect();
          const t = w0.tickAtPx(rect.width * 0.4, rect.width);
          let onSample = false, nearest = Infinity, period = 0;
          for (const p of w0.cfg.signals) {
            const h = __cockpit.histories.get(p);
            if (!h || !h.size) continue;
            if (h.valueAt(tick) !== null) onSample = true;
            const i = h.indexAtOrAfter(t);
            for (const j of [i - 1, i]) {
              if (j < 0 || j >= h.size || h.valueAtIndex(j) === null) continue;
              const d = Math.abs(h.tickAtIndex(j) - t);
              if (d < nearest) { nearest = d; period = h.period; }
            }
          }
          const [v0, v1] = w0.viewWindow();
          const bound = Math.max(period, ((v1 - v0) / rect.width) * 4);
          return { tick, t, onSample, d: Math.abs(tick - t), nearest, bound,
                   signals: w0.cfg.signals.length };
        }"""
    )
    # The nearest sample is well inside the snap bound here (a live plot at a
    # 30 s span), so pointing must land on it — the fallback to the pointed
    # time belongs to the in-gap case.
    check(
        "views_005 pointing lands the cursor on a sample",
        snap["onSample"] and snap["nearest"] <= snap["bound"],
        snap,
    )
    check(
        "views_005 that sample is the nearest across the plot's signals",
        abs(snap["d"] - snap["nearest"]) < 1e-6,
        snap,
    )
    page.mouse.move(0, 0)
    page.evaluate("async () => { __cockpit.clearCursor(); " + SETTLE_CURSOR_JS + " }")
    page.evaluate("() => __cockpit.timeline.resume()")

    # ── [test->app~views_006~1] table latest vs at-cursor + formatting ──
    page.evaluate(
        """() => { const t = __cockpit.addWidget({ type: 'table', signals: [] });
          t.addSignal('task1msRuns');
          __cockpit.addWatch('app_motorControl_data.channels[0].faultLatched', 200);
          t.addSignal('app_motorControl_data.channels[0].faultLatched'); }"""
    )
    wait_for_samples(page, "app_motorControl_data.channels[0].faultLatched", 5)
    page.evaluate("() => __cockpit.forEachWidget(w => w.refresh())")
    body = page.locator(".value-table").inner_text()
    check("views_006 integer renders whole", "." not in body.split("task1msRuns")[1].split("\n")[0], body[:120])
    check("views_006 bool renders true/false", ("true" in body) or ("false" in body), body[:160])
    # The rendered value may lag latest() by one rAF batch on a fast stream,
    # so assert it is a *recent* history value, read in the same JS turn.
    live = page.evaluate(
        """() => { const row = [...document.querySelectorAll('.value-table tr')]
             .find(r => r.textContent.includes('task1msRuns'));
           const m = row && row.textContent.match(/task1msRuns\\s*(\\d+)/);
           const shown = m ? parseInt(m[1], 10) : NaN;
           const recent = __cockpit.histories.get('task1msRuns').values.slice(-40);
           return { shown, ok: recent.includes(shown) }; }"""
    )
    check("views_006 latest value live", live["ok"], live["shown"])
    page.evaluate(f"async () => {{ __cockpit.setCursorTick({cursor_tick}); {SETTLE_CURSOR_JS} }}")
    at_cursor = page.locator(".table-widget .table-mode-tag").inner_text()
    check("views_006 at-cursor mode tag", "at cursor" in at_cursor, at_cursor)
    # The row VALUE must be the sample at the cursor time (not the latest),
    # alongside its type and period cells. The u32 in the regex pins the
    # type cell; the period cell must echo the watch's period.
    at_row = page.evaluate(
        f"""() => {{
          const row = [...document.querySelectorAll('.value-table tr')]
            .find(r => r.textContent.includes('task1msRuns'));
          const m = row && row.textContent.match(/task1msRuns\\s*(\\d+)\\s*u32/);
          const w = __cockpit.store.watched.get('task1msRuns');
          return {{
            shown: m ? parseInt(m[1], 10) : null,
            expect: __cockpit.histories.get('task1msRuns').valueAt({cursor_tick}),
            period: row ? row.textContent.includes(__cockpit.periodLabel(w.period_cycles)) : false,
          }};
        }}"""
    )
    check(
        "views_006 at-cursor row reads the value at that time with type + period",
        at_row["shown"] is not None
        and at_row["shown"] == at_row["expect"]
        and at_row["period"],
        at_row,
    )
    page.evaluate("() => __cockpit.clearCursor()")

    # ── [test->app~views_007~1] axes configuration: per-signal L/R assignment
    #    renders one vs two labeled axes; auto follows; manual holds ──
    wid = page.evaluate(
        "() => { let id = null; __cockpit.forEachWidget(w => { if (!id && w.setSide) id = w.cfg.id; }); return id; }"
    )
    check("views_007 a multi-signal plot exists", wid is not None, wid)
    widget_eval(
        page, wid,
        f"(w) => {{ if (w.cfg.signals.length < 2) w.addSignal({VEL_M!r}); }}",
    )
    page.click(f"[data-widget-id='{wid}'] .widget-menu")
    page.wait_for_selector(".axes-popover")
    page.locator(".axes-popover .axes-row").first.locator("[data-side='R']").click()
    right_labels = page.eval_on_selector_all(
        ".plot-widget--split .y-axis--right span", "els => els.map(e => e.textContent)"
    )
    left_labels = page.eval_on_selector_all(
        ".plot-widget--split .y-axis--left span", "els => els.map(e => e.textContent)"
    )
    check("views_007 assignment renders right-scale labels", len(right_labels) == 5, right_labels)
    check(
        "views_007 scales are distinct",
        len(left_labels) > 0 and right_labels != left_labels,
        (left_labels, right_labels),
    )
    derived = page.locator(f"[data-widget-id='{wid}'] .axis-mode--derived").inner_text()
    check("views_007 derived chip reads split", derived == "split", derived)

    # ── [test->app~views_005~1] split axes: the readout lists BOTH scale
    #    groups' values at once (regression: the paged readout dropped the
    #    right-axis signal from the hover popup) ──
    newest = page.evaluate("() => __cockpit.histories.get('task1msRuns').newestTick()")
    page.evaluate(f"async () => {{ __cockpit.setCursorTick({newest - 500}); {SETTLE_CURSOR_JS} }}")
    ro = page.locator(f"[data-widget-id='{wid}'] .cursor-readout")
    nsig = widget_eval(page, wid, "(w) => w.cfg.signals.length")
    rows = ro.locator(".readout-row").count()
    labels = ro.locator(".readout-group-label").all_inner_texts()
    check(
        "views_005 split readout lists both groups' values at once",
        rows == nsig and nsig >= 2 and len(labels) == 2,
        (rows, nsig, labels),
    )
    page.evaluate("() => __cockpit.clearCursor()")

    # Auto vs manual on a scratch plot fed a monotonic (ramp-kind) signal.
    ramp = page.evaluate(
        "() => (__cockpit.store.signals.find(s => (s.kind === 'u16' || s.kind === 'u32')"
        " && !__cockpit.store.watched.has(s.path)) || {}).path || null"
    )
    check("views_007 a ramp-kind signal exists for the auto check", ramp is not None, ramp)
    scratch = add_plot_with(page, [ramp], 20)
    wait_for_samples(page, ramp, 100)

    def scale_l(widget_id):
        return widget_eval(page, widget_id, "(w) => w.ranges().L ?? null")

    # A following axis needs a moving window: make sure the timeline is
    # live, and bring the scratch plot (last in the workspace, possibly
    # off-screen with no height, where a plot skips its refresh) into view.
    page.evaluate("() => __cockpit.timeline.resume()")
    widget_eval(page, scratch, "(w) => { w.el.scrollIntoView({ block: 'center' }); w.refresh(); return true; }")
    a1 = scale_l(scratch)
    newest1 = page.evaluate(f"() => __cockpit.histories.get({ramp!r}).newestTick()")
    # Progress-bound, not wall-clock-bound: the mock's stream advances as
    # fast as the runner lets it (a macOS runner spent 15 s inside one
    # backfill). Wait for 2 s of stream time, then for the axis to follow.
    grew = True
    try:
        page.wait_for_function(
            f"() => __cockpit.histories.get({ramp!r}).newestTick() >= {newest1} + 2000",
            timeout=90000,
        )
        page.wait_for_function(
            f"""() => {{ let r = null;
              __cockpit.forEachWidget(w => {{ if (w.cfg.id === {scratch!r}) {{ w.refresh(); r = w.ranges().L; }} }});
              return r && JSON.stringify(r) !== {json.dumps(json.dumps(a1))}; }}""",
            timeout=30000,
        )
    except Exception:
        grew = False
    a2 = scale_l(scratch)
    axis_state = widget_eval(
        page, scratch,
        "(w) => ({ mode: __cockpit.store.timeline.mode, window: w.window,"
        " newest: __cockpit.histories.get(w.cfg.signals[0])?.newestTick() ?? null,"
        " size: w.el.querySelector('.plot-canvas').getBoundingClientRect().height,"
        " conn: __cockpit.store.connection.state, mock: window.__devmockDiag?.(),"
        " heapMB: Math.round((performance.memory?.usedJSHeapSize ?? 0) / 1048576) })",
    )
    check(
        "views_007 auto axis follows the signal's extents",
        grew and a1 is not None and a2 is not None and (a2[1] > a1[1] or a2[0] < a1[0]),
        (a1, a2, axis_state),
    )

    page.click(f"[data-widget-id='{scratch}'] .widget-menu")
    page.wait_for_selector(".axes-popover .axes-scale")
    page.click(".axes-popover [data-mode='manual']")
    page.fill(".axes-popover [data-rmin]", "0")
    page.fill(".axes-popover [data-rmax]", "100")
    page.locator(".axes-popover [data-rmax]").press("Tab")
    m1 = scale_l(scratch)
    page.wait_for_timeout(400)
    m2 = scale_l(scratch)
    check("views_007 manual bounds hold while values clip", m1 == [0, 100] and m2 == [0, 100], (m1, m2))
    page.fill(".axes-popover [data-rmin]", "500")
    page.locator(".axes-popover [data-rmin]").press("Tab")
    invalid = page.evaluate("() => !!document.querySelector('.axes-popover .scale-range.is-invalid')")
    m3 = scale_l(scratch)
    check("views_007 invalid manual pair rejected, bounds kept", invalid and m3 == [0, 100], (invalid, m3))

    # ── [test->app~views_004~1] deselect via the configuration menu ──
    page.click(".axes-popover .axes-row [data-deselect]")
    left_state = widget_eval(
        page, scratch,
        "(w) => ({ n: w.cfg.signals.length, hint: !w.el.querySelector('.plot-empty-hint').hidden })",
    )
    check(
        "views_004 deselect leaves the widget with its drop hint",
        left_state == {"n": 0, "hint": True},
        left_state,
    )
    check(
        "views_004 last-holder deselect removes the watch",
        page.evaluate(f"() => !__cockpit.store.watched.has({ramp!r})"),
    )
    page.keyboard.press("Escape")
    popover_gone = page.evaluate("() => !document.querySelector('.axes-popover')")
    check("views_007 Escape dismisses the popover", popover_gone)
    widget_eval(page, scratch, "(w) => w.hooks.onRemove(w.cfg.id)")
    # Flush the deselect's debounced re-commit NOW: the mock restarts its
    # stream on acceptance, and the timeline block must not race that.
    page.evaluate("() => __cockpit.commit()")
    wait_for_samples(page, "task1msRuns", 200)

    # ── [test->app~views_011~1] trace colors consistent across legends ──
    # (color identity is Trace appearance's requirement since the 011 split)
    color_ok = page.evaluate(
        """() => { const norm = (c) => { const d = document.createElement('i');
             d.style.color = c; document.body.appendChild(d);
             const v = getComputedStyle(d).color; d.remove(); return v; };
           let ok = true, seen = 0;
           document.querySelectorAll('.widget-legend .legend-entry').forEach(e => {
             const path = e.getAttribute('title');
             const bar = e.querySelector('.legend-bar');
             if (!__cockpit.store.watched.has(path) || !bar) return;
             seen++;
             const expect = norm(__cockpit.appearance.resolvedColor(path));
             if (getComputedStyle(bar).backgroundColor !== expect) ok = false;
           });
           return ok && seen > 0; }"""
    )
    check("views_011 trace color consistent across legends", color_ok)

    # ── [test->app~views_008~1] timeline time base: span, pause, resume ──
    page.click(".timeline-bar [data-span='30000']")
    widths = page.evaluate(
        "() => { const ws = []; __cockpit.forEachWidget(w => { if (w.window) ws.push(Math.round(w.window[1] - w.window[0])); }); return ws; }"
    )
    check("views_008 span renders 30 s on every plot", len(widths) == 2 and all(w == 30000 for w in widths), widths)

    page.click(".timeline-bar [data-pause]")
    frozen1 = page.evaluate("() => JSON.stringify(__cockpit.timeline.get().window)")
    newest_before = page.evaluate("() => __cockpit.histories.get('task1msRuns').newestTick()")
    advanced = True
    try:
        page.wait_for_function(
            f"() => __cockpit.histories.get('task1msRuns').newestTick() > {newest_before}",
            timeout=8000,
        )
    except Exception:
        advanced = False
    page.evaluate("() => __cockpit.forEachWidget(w => w.refresh())")
    frozen2 = page.evaluate("() => JSON.stringify(__cockpit.timeline.get().window)")
    newest_after = page.evaluate("() => __cockpit.histories.get('task1msRuns').newestTick()")
    check("views_008 pause freezes the window", frozen1 == frozen2, (frozen1, frozen2))
    check("views_008 acquisition continues while paused", advanced and newest_after > newest_before, (newest_before, newest_after))

    # ── [test->app~views_009~1] paused range control: zoom, select, pan ──
    win0 = page.evaluate("() => __cockpit.timeline.get().window")
    cursor_t = int(win0[0] + (win0[1] - win0[0]) * 0.25)
    page.evaluate(f"async () => {{ __cockpit.setCursorTick({cursor_t}); {SETTLE_CURSOR_JS} }}")
    canvas = page.locator(".plot-widget .plot-canvas").first
    canvas.dispatch_event("wheel", {"deltaY": -300, "bubbles": True, "cancelable": True})
    win1 = page.evaluate("() => __cockpit.timeline.get().window")
    check(
        "views_009 wheel zooms in about the cursor",
        (win1[1] - win1[0]) < (win0[1] - win0[0]) and win1[0] <= cursor_t <= win1[1],
        (win0, win1, cursor_t),
    )
    synced = page.evaluate(
        "() => { const t = __cockpit.timeline.get().window; let ok = true;"
        " __cockpit.forEachWidget(w => { if (w.window && (Math.abs(w.window[0] - t[0]) > 1 || Math.abs(w.window[1] - t[1]) > 1)) ok = false; });"
        " return ok; }"
    )
    check("views_009 zoom applies to every plot", synced)

    # The free canvas scrolls; earlier clicks may have scrolled this plot out
    # of the viewport, and real mouse events land on whatever is at the
    # coordinates. Park it center-screen before the drag work.
    canvas.evaluate("el => el.scrollIntoView({ block: 'center' })")
    box = canvas.bounding_box()
    y = box["y"] + box["height"] / 2
    page.mouse.move(box["x"] + box["width"] * 0.3, y)
    page.mouse.down()
    page.mouse.move(box["x"] + box["width"] * 0.6, y, steps=5)
    page.mouse.up()
    win2 = page.evaluate("() => __cockpit.timeline.get().window")
    exp0 = win1[0] + (win1[1] - win1[0]) * 0.3
    exp1 = win1[0] + (win1[1] - win1[0]) * 0.6
    tol = (win1[1] - win1[0]) * 0.06
    check(
        "views_009 drag-select zooms every plot to the range",
        abs(win2[0] - exp0) < tol and abs(win2[1] - exp1) < tol,
        (win2, exp0, exp1),
    )

    page.evaluate("() => __cockpit.timeline.panBy(10_000_000)")
    win3 = page.evaluate("() => __cockpit.timeline.get().window")
    pspan = page.evaluate("() => __cockpit.timeline.get().pausedSpan")
    check(
        "views_009 pan clamps at the span edge, scale kept",
        abs(win3[1] - pspan[1]) < 1 and abs((win3[1] - win3[0]) - (win2[1] - win2[0])) < 1,
        (win3, pspan),
    )
    canvas.dispatch_event("wheel", {"deltaY": -240, "deltaX": 0, "shiftKey": True, "bubbles": True, "cancelable": True})
    win4 = page.evaluate("() => __cockpit.timeline.get().window")
    check(
        "views_009 shift-wheel pans at fixed scale",
        win4[0] < win3[0] and abs((win4[1] - win4[0]) - (win3[1] - win3[0])) < 1,
        (win3, win4),
    )

    # zoom-in floor: the spec's 1 ms bound
    page.evaluate(
        "() => { const w = __cockpit.timeline.get().window;"
        " __cockpit.timeline.zoomAt((w[0] + w[1]) / 2, 1e-9); }"
    )
    floor_w = page.evaluate("() => { const w = __cockpit.timeline.get().window; return w[1] - w[0]; }")
    check("views_009 zoom-in stops at 1 ms", abs(floor_w - 1) < 0.1, floor_w)

    # ── [test->app~views_009~1] a step into the bound leaves the range
    #    unchanged: with the width pinned, the old re-centering slid the
    #    window toward the wheel's anchor — zoom must never read as pan.
    #    The cursor sits OFF-center (25%), the drift repro's shape. ──
    page.evaluate(
        "() => { const w = __cockpit.timeline.get().window;"
        " __cockpit.setCursorTick(Math.round(w[0] + (w[1] - w[0]) * 0.25)); }"
    )
    at_floor = page.evaluate("() => [...__cockpit.timeline.get().window]")
    for _ in range(3):
        canvas.dispatch_event("wheel", {"deltaY": -300, "bubbles": True, "cancelable": True})
    still = page.evaluate("() => [...__cockpit.timeline.get().window]")
    check(
        "views_009 zoom-in at the floor is a dead stop, both edges pinned",
        still == at_floor,
        (at_floor, still),
    )

    # ── [test->app~views_009~1] with NO cursor held, zoom anchors at the
    #    window's center; zoom-out clamps at the paused span, dead-stop ──
    page.evaluate("() => __cockpit.clearCursor()")
    wc0 = page.evaluate("() => [...__cockpit.timeline.get().window]")
    canvas.dispatch_event("wheel", {"deltaY": 300, "bubbles": True, "cancelable": True})
    wc1 = page.evaluate("() => [...__cockpit.timeline.get().window]")
    check(
        "views_009 cursor-less zoom is center-anchored",
        (wc1[1] - wc1[0]) > (wc0[1] - wc0[0])
        and abs((wc1[0] + wc1[1]) - (wc0[0] + wc0[1])) / 2 <= (wc1[1] - wc1[0]) * 0.02 + 1,
        (wc0, wc1),
    )
    page.evaluate(
        "() => { const w = __cockpit.timeline.get().window;"
        " __cockpit.timeline.zoomAt((w[0] + w[1]) / 2, 1e9); }"
    )
    pspan_out = page.evaluate("() => __cockpit.timeline.get().pausedSpan")
    at_span = page.evaluate("() => [...__cockpit.timeline.get().window]")
    check(
        "views_009 zoom-out clamps at the paused span",
        abs(at_span[0] - pspan_out[0]) < 1 and abs(at_span[1] - pspan_out[1]) < 1,
        (at_span, pspan_out),
    )
    for _ in range(3):
        canvas.dispatch_event("wheel", {"deltaY": 300, "bubbles": True, "cancelable": True})
    still_out = page.evaluate("() => [...__cockpit.timeline.get().window]")
    check(
        "views_009 zoom-out at the span is a dead stop, both edges pinned",
        still_out == at_span,
        (at_span, still_out),
    )

    # a sub-6 px drag is a click, not a selection
    wf0 = page.evaluate("() => [...__cockpit.timeline.get().window]")
    page.mouse.move(box["x"] + box["width"] * 0.5, y)
    page.mouse.down()
    page.mouse.move(box["x"] + box["width"] * 0.5 + 3, y)
    page.mouse.up()
    wf1 = page.evaluate("() => [...__cockpit.timeline.get().window]")
    check("views_009 sub-6px drag does not zoom", wf0 == wf1, (wf0, wf1))

    # wheel outside any plot canvas leaves the range alone
    page.locator(".workspace").dispatch_event(
        "wheel", {"deltaY": -300, "bubbles": True, "cancelable": True}
    )
    wf2 = page.evaluate("() => [...__cockpit.timeline.get().window]")
    check("views_009 wheel outside plots leaves the range", wf1 == wf2, (wf1, wf2))

    # theme switch while paused keeps the window
    page.evaluate("() => document.documentElement.setAttribute('data-theme', 'neon')")
    wf3 = page.evaluate("() => [...__cockpit.timeline.get().window]")
    page.evaluate("() => document.documentElement.setAttribute('data-theme', 'warm')")
    check("views_008 theme switch keeps the paused window", wf2 == wf3, (wf2, wf3))

    # resume mid-drag: the pending selection dies with the pause
    page.mouse.move(box["x"] + box["width"] * 0.2, y)
    page.mouse.down()
    page.mouse.move(box["x"] + box["width"] * 0.5, y, steps=3)
    page.evaluate("() => __cockpit.timeline.resume()")
    page.mouse.up()
    mid_drag = page.evaluate(
        "() => ({ mode: __cockpit.timeline.get().mode, win: __cockpit.timeline.get().window })"
    )
    check(
        "views_009 resume mid-drag cancels the selection",
        mid_drag["mode"] == "live" and mid_drag["win"] is None,
        mid_drag,
    )
    page.evaluate("() => __cockpit.timeline.pause()")

    page.click(".timeline-bar [data-resume]")
    page.wait_for_timeout(150)
    page.evaluate("() => __cockpit.forEachWidget(w => w.refresh())")
    resumed = page.evaluate(
        "() => { const t = __cockpit.timeline.get(); const n = __cockpit.histories.get('task1msRuns').newestTick();"
        " let w0 = null; __cockpit.forEachWidget(w => { if (!w0 && w.window) w0 = w.window; });"
        " return { mode: t.mode, span: t.span_ms, w0, n }; }"
    )
    check(
        "views_008 resume returns every plot to the live span",
        resumed["mode"] == "live" and abs((resumed["w0"][1] - resumed["w0"][0]) - resumed["span"]) < 1,
        resumed,
    )
    check(
        "views_008 live edge includes paused-interval samples",
        abs(resumed["w0"][1] - resumed["n"]) < 200 and resumed["n"] > newest_after,
        resumed,
    )

    page.click(".timeline-bar [data-span='5000']")
    w5 = page.evaluate(
        "() => { let w0 = null; __cockpit.forEachWidget(w => { if (!w0 && w.window) w0 = w.window; });"
        " return Math.round(w0[1] - w0[0]); }"
    )
    check("views_008 span change after resume applies immediately", w5 == 5000, w5)
    page.click(".timeline-bar [data-span='30000']")

    for _ in range(10):
        page.evaluate("() => { __cockpit.timeline.pause(); __cockpit.timeline.resume(); }")
    rapid = page.evaluate("() => __cockpit.timeline.get().mode")
    check("views_008 rapid pause/resume ends live", rapid == "live", rapid)

    page.evaluate("() => __cockpit.clearCursor()")

    # ── [test->app~views_004~1] restart restores layout, signals, colors —
    #    and the axes configuration (sides + scale modes + manual bounds) ──
    page.evaluate(
        "() => { let done = false; __cockpit.forEachWidget(w => {"
        " if (!done && w.setScaleMode && w.cfg.signals.length) { w.setScaleMode('L', 'manual'); done = true; } }); }"
    )
    def full_snapshot():
        core = page.evaluate(
            "() => ({ n: document.querySelectorAll('.widget').length,"
            " watched: [...__cockpit.store.watched.keys()].sort(),"
            " colors: [...__cockpit.store.watched.keys()].map(p => __cockpit.appearance.resolvedColor(p)).sort() })"
        )
        core["axes"] = widget_cfgs(page, ["sides", "scales"])
        return core

    before = full_snapshot()
    restart(page, load_elf=True, wait_js="() => document.querySelectorAll('.widget').length > 0")
    after = full_snapshot()
    check(
        "views_004 restart restores arrangement/signals/colors/axes config",
        before == after,
        f"{before} != {after}",
    )

    # ── [test->app~views_008~1] sacred pause: span kept, catch-up capped, honest gap ──
    boot(page)
    add_plot_with(page, ["task1msRuns"])
    wait_for_samples(page, "task1msRuns", 200)
    page.click(".timeline-bar [data-pause]")
    ps = page.evaluate("() => [...__cockpit.timeline.get().pausedSpan]")
    # A synthetic stream far ahead of real time, through the real append path:
    # one burst inside the 120 s catch-up cap, one far past it.
    page.evaluate(
        "(ps) => { const h = __cockpit.histories.get('task1msRuns');"
        " const a = []; for (let t = 1000; t <= 1100; t++) a.push([Math.round(ps[1]) + t, 1]);"
        " h.append(a);"
        " const b = []; for (let t = 130000; t <= 130100; t++) b.push([Math.round(ps[1]) + t, 2]);"
        " h.append(b); }",
        ps,
    )
    kept = page.evaluate(
        "() => { const h = __cockpit.histories.get('task1msRuns');"
        " return { newest: h.newestTick(), oldest: h.ticks[0] }; }"
    )
    check(
        "views_008 paused catch-up caps appends at 120 s",
        kept["newest"] <= ps[1] + 120000,
        (kept, ps),
    )
    check(
        "views_008 paused span start is never trimmed",
        kept["oldest"] <= ps[0] + 1,
        (kept, ps),
    )
    page.click(".timeline-bar [data-resume]")
    page.evaluate(
        "(ps) => { const h = __cockpit.histories.get('task1msRuns');"
        " const c = []; for (let t = 130200; t <= 130260; t++) c.push([Math.round(ps[1]) + t, 3]);"
        " h.append(c); }",
        ps,
    )
    gap_ok = page.evaluate(
        "(ps) => { const h = __cockpit.histories.get('task1msRuns');"
        " return h.gaps.some(([a, b]) => a <= Math.round(ps[1]) + 1101 && b >= Math.round(ps[1]) + 130000); }",
        ps,
    )
    check("views_008 resume after a marathon pause shows an honest gap", gap_ok, ps)

    # ═══ bench batch 2: filter, watch panel ═══
    # (Corner-resize coverage lives in batch 5's mixed-workspace geometry
    # round-trip, which pins exact px deltas — strictly stronger.)

    # ── [test->app~obs_005~1] filter: substring / glob / regex / invalid ──
    fresh_boot(page)

    def filter_paths(q, until=None):
        # The filter applies after a 120 ms debounce; on a loaded host the
        # debounce + re-render can outlive any flat sleep (CI flake: the
        # read saw the previous query's list). Callers pass `until` — a JS
        # predicate over the presented list stating THIS query's end-state
        # — so the read never races the debounce. The flat wait remains
        # only for the cache-poll loop, whose result legitimately may not
        # change between retries.
        page.fill(".picker-search input", q)
        if until:
            page.wait_for_function(until, timeout=8000)
        else:
            page.wait_for_timeout(250)  # filter debounce is 120 ms
        return page.evaluate("() => __cockpit.store.signals.map(s => s.path)")

    # The picker's full-namespace cache loads async after the ELF; poll with
    # the match-all glob (an empty fill fires no input event) until a filter
    # pass sees the whole 704.
    full = 0
    for _ in range(20):
        full = len(filter_paths("*"))
        if full > 600:
            break
        page.wait_for_timeout(200)
    check("obs_005 full namespace cached for filtering", full > 600, full)

    # Mixed-case query: the match must be case-insensitive.
    sub = filter_paths(
        "Velocity",
        until=f"""() => {{ const l = __cockpit.store.signals.map(s => s.path);
            return l.length > 0 && l.length < {full}
                && l.every(p => p.toLowerCase().includes('velocity')); }}""",
    )
    check(
        "obs_005 substring narrows to matches, case-insensitively",
        len(sub) > 0 and all("velocity" in p.lower() for p in sub) and len(sub) < full,
        (len(sub), full),
    )
    glob = filter_paths(
        "chan*velocity",
        until="""() => { const l = __cockpit.store.signals.map(s => s.path);
            return l.length > 0 && l.every(p => p.toLowerCase().includes('chan')
                && p.toLowerCase().includes('velocity')); }""",
    )
    check(
        "obs_005 glob * matches any run",
        len(glob) > 0 and all("chan" in p.lower() and "velocity" in p.lower() for p in glob),
        glob[:3],
    )
    rex = filter_paths(
        r"buf\[1[0-2]\]",
        until="""() => { const l = __cockpit.store.signals.map(s => s.path);
            return l.length === 3 && l.every(p => p.startsWith('est_flux_data.buf[1')); }""",
    )
    check(
        "obs_005 regex matches exactly",
        sorted(rex) == [f"est_flux_data.buf[{i}]" for i in (10, 11, 12)],
        rex[:5],
    )
    bad = filter_paths(
        "velocity(",
        until="() => __cockpit.store.signals.length === 0",
    )
    check("obs_005 invalid regex falls back to substring", bad == [], bad[:3])
    restored = filter_paths(
        "",
        until=f"() => __cockpit.store.signals.length === {full}",
    )
    check("obs_005 clearing the filter restores the namespace", len(restored) == full, (len(restored), full))

    # ── [test->app~views_010~1] the watch panel ──
    add_plot_with(page, ["task1msRuns"])
    # Watching adds a panel row whose value cell tracks the newest sample
    # (the waits are the asserts).
    page.wait_for_selector(".watch-row[data-path='task1msRuns']")
    v1 = page.locator(".watch-row [data-value]").first.inner_text()
    page.wait_for_function(
        f"() => document.querySelector('.watch-row [data-value]').textContent !== {v1!r}",
        timeout=5000,
    )
    installs_before = page.evaluate("() => (window.__devmockInstalls || []).length")
    page.click(".watch-row[data-path='task1msRuns'] [data-period='200']")
    page.wait_for_function(
        f"() => (window.__devmockInstalls || []).length === {installs_before} + 1",
        timeout=5000,
    )
    last = page.evaluate("() => window.__devmockInstalls.at(-1)")
    check(
        "views_010 period edit reaches the device as one recommitted list",
        len(last) == 1 and last[0]["path"] == "task1msRuns" and last[0]["period_cycles"] == 200,
        last,
    )
    page.click(".watch-row[data-path='task1msRuns'] .watch-remove")
    gone = page.evaluate(
        """() => ({
          rows: document.querySelectorAll('.watch-row').length,
          watched: __cockpit.store.watched.size,
          held: (() => { let n = 0; __cockpit.forEachWidget(w => n += w.cfg.signals.length); return n; })(),
          hint: !document.querySelector('.plot-empty-hint')?.hidden,
        })"""
    )
    check(
        "views_010 panel remove unwatches everywhere, widgets remain",
        gone["rows"] == 0 and gone["watched"] == 0 and gone["held"] == 0 and gone["hint"],
        gone,
    )

    # ── [test->app~obs_003~1] a drop-join of an already-watched signal keeps
    #    its period (regression: addWatch reset a 1 ms watch back to 10 ms) ──
    page.evaluate("() => __cockpit.addWatch('task1msRuns', 200)")
    page.evaluate("() => __cockpit.setPeriod('task1msRuns', 20)")
    page.wait_for_selector(
        ".watch-row[data-path='task1msRuns'] [data-period='20'].is-selected"
    )
    first_plot = page.evaluate("() => document.querySelector('.plot-widget').dataset.widgetId")
    drop_signal(page, "task1msRuns", widget_id=first_plot)
    after_drop = page.evaluate(
        """() => ({
          period: __cockpit.store.watched.get('task1msRuns')?.period_cycles,
          joined: (() => { let j = false; __cockpit.forEachWidget(w =>
            { if (w.cfg.signals.includes('task1msRuns')) j = true; }); return j; })(),
          seg: !!document.querySelector(
            ".watch-row[data-path='task1msRuns'] [data-period='20'].is-selected"),
        })"""
    )
    check(
        "obs_003 drop-join keeps the 1 ms period and joins the widget",
        after_drop["period"] == 20 and after_drop["joined"] and after_drop["seg"],
        after_drop,
    )
    # Leave the workspace as views_010 left it (unwatched, emptied plot).
    page.click(".watch-row[data-path='task1msRuns'] .watch-remove")

    # ══ the one-cycle period end to end: the 20 kHz label, a 10 ms signal on
    #    the same timeline, the full-retention 60 s span, and the board's
    #    budget-based refusal of an over-wide one-cycle list ══
    FAST_S = "app_motorControl_data.channels[0].iQ_a"
    SLOW_S = "app_motorControl_data.channels[0].busCurrent"
    page.evaluate(
        f"() => {{ __cockpit.addWatch({FAST_S!r}, 1); __cockpit.addWatch({SLOW_S!r}, 200); }}"
    )
    mixed = page.evaluate(
        "(paths) => { const w = __cockpit.addWidget({ type: 'plot', signals: [] });"
        "  for (const p of paths) w.addSignal(p); return w.cfg.id; }",
        [FAST_S, SLOW_S],
    )
    page.wait_for_function(
        "() => __cockpit.store.traceStatus && __cockpit.store.traceStatus.link_rate_bytes_per_s > 0",
        timeout=8000,
    )
    wait_for_samples(page, FAST_S, 150_000)
    wait_for_samples(page, SLOW_S, 5000)

    # ── [test->app~views_010~1] the period reads as a rate at one cycle ──
    labels = page.evaluate(
        f"""() => ({{
          opt: document.querySelector(".watch-row[data-path='{FAST_S}'] [data-period='1']")?.textContent,
          fast_sel: !!document.querySelector(".watch-row[data-path='{FAST_S}'] [data-period='1'].is-selected"),
          slow_sel: !!document.querySelector(".watch-row[data-path='{SLOW_S}'] [data-period='200'].is-selected"),
          legend: [...document.querySelector('[data-widget-id="{mixed}"]')
            .querySelectorAll('.legend-period')].map(e => e.textContent).sort(),
        }})"""
    )
    check(
        "views_010 the one-cycle period reads 20 kHz in the panel and legend",
        labels["opt"] == "20 kHz"
        and labels["fast_sel"]
        and labels["slow_sel"]
        and labels["legend"] == ["10 ms", "20 kHz"],
        labels,
    )

    # ── [test->app~views_006~1] the table's period column names it too ──
    tid = page.evaluate(
        "(paths) => { const t = __cockpit.addWidget({ type: 'table', signals: [] });"
        "  for (const p of paths) t.addSignal(p); return t.cfg.id; }",
        [FAST_S, SLOW_S],
    )
    cells = page.evaluate(
        f"""() => [...document.querySelector('[data-widget-id="{tid}"]')
             .querySelectorAll('td.col-period')].map(e => e.textContent.trim()).sort()"""
    )
    check("views_006 the table period column names the rate", cells == ["10 ms", "20 kHz"], cells)

    # ── [test->app~obs_004~1] both periods demux onto one tick domain ──
    align = page.evaluate(
        f"""() => {{
          const f = __cockpit.histories.get({FAST_S!r});
          const sl = __cockpit.histories.get({SLOW_S!r});
          const win = __cockpit.timeline.currentWindow();
          return {{
            fast_period: f.period, slow_period: sl.period,
            newest_skew: Math.abs(f.newestTick() - sl.newestTick()),
            fast_in_window: f.newestTick() > win[0] && f.newestTick() <= win[1] + 100,
            slow_in_window: sl.newestTick() > win[0] && sl.newestTick() <= win[1] + 100,
            fast_step: f.tickAtIndex(1) - f.tickAtIndex(0),
          }};
        }}"""
    )
    check(
        "obs_004 one-cycle and 10 ms signals share one tick domain",
        align["fast_period"] == 0.05
        and align["slow_period"] == 10
        and abs(align["fast_step"] - 0.05) < 1e-9
        and align["newest_skew"] < 100
        and align["fast_in_window"]
        and align["slow_in_window"],
        align,
    )

    # ── [test->app~views_008~1] a one-cycle signal fills a 60 s span: it
    #    carries the same retention as every other period ──
    page.evaluate("() => __cockpit.timeline.setSpan(60000)")
    page.wait_for_timeout(400)
    retain = page.evaluate(
        f"""() => {{
          const f = __cockpit.histories.get({FAST_S!r});
          const sl = __cockpit.histories.get({SLOW_S!r});
          const [t0, t1] = __cockpit.timeline.currentWindow();
          const i0 = f.indexAtOrAfter(t0);
          return {{
            span: t1 - t0,
            fast_extent: f.newestTick() - f.tickAtIndex(0),
            slow_extent: sl.newestTick() - sl.tickAtIndex(0),
            fast_lead: t0 - f.tickAtIndex(0),
            fast_in_window: f.newestTick() - f.tickAtIndex(i0),
            fast_in_window_count: f.size - i0,
          }};
        }}"""
    )
    check(
        "views_008 a one-cycle signal fills a 60 s span",
        abs(retain["span"] - 60_000) < 1
        and retain["fast_extent"] > 59_000
        and retain["fast_lead"] >= 0
        and retain["fast_in_window"] > 59_000
        and retain["fast_in_window_count"] > 1_000_000
        and retain["slow_extent"] > 59_000,
        retain,
    )
    page.evaluate("() => __cockpit.timeline.setSpan(10000)")

    # ── [test->app~views_008~1] and it retains what arrives while paused:
    #    resuming inside the 120 s catch-up shows no hole at the pause ──
    paused_at = page.evaluate(
        f"""() => {{
          const t = __cockpit.histories.get({FAST_S!r}).newestTick();
          __cockpit.timeline.pause();
          return t;
        }}"""
    )
    page.wait_for_function(
        f"(t) => __cockpit.histories.get({FAST_S!r}).newestTick() > t + 2000",
        arg=paused_at,
        timeout=15_000,
    )
    page.evaluate("() => __cockpit.timeline.resume()")
    page.wait_for_timeout(200)
    across = page.evaluate(
        f"""(t) => {{
          const f = __cockpit.histories.get({FAST_S!r});
          const i = f.indexAtOrAfter(t);
          const grew = f.newestTick() - t;
          let worst = 0;
          for (const [a, b] of f.gapsIn(t, t + grew)) worst = Math.max(worst, b - a);
          return {{ grew, count: f.size - i, worst_gap: worst }};
        }}""",
        paused_at,
    )
    check(
        "views_008 a one-cycle signal retains the samples that arrive while paused",
        across["grew"] > 2_000
        # 20 samples/ms over the paused interval, less the mock's ~120 ms
        # dropouts; a lost pause interval would read as a single huge gap.
        and across["count"] > across["grew"] * 18
        and across["worst_gap"] < 500,
        across,
    )

    # ── [test->app~obs_003~1] a one-cycle list past the link budget is
    #    refused by the board (six 4-byte 20 kHz entries put r at 530 625 B/s,
    #    over the 480 000 B/s budget); the app presents the cause and the
    #    prior list keeps running ──
    surplus = [f"est_flux_data.buf[{i}]" for i in range(6)]
    before = page.evaluate(f"() => __cockpit.histories.get({FAST_S!r}).newestTick()")
    page.evaluate("(paths) => { for (const p of paths) __cockpit.addWatch(p, 1); }", surplus)
    page.wait_for_selector(".reject-scrim", timeout=8000)
    refusal = page.evaluate(
        """() => ({
          cause: document.querySelector('.reject-reason-text')?.textContent,
          verdict: __cockpit.store.budgetVerdict,
          fixes: [...document.querySelectorAll('[data-fixlabel]')].map(e => e.textContent),
        })"""
    )
    page.wait_for_function(
        f"() => __cockpit.histories.get({FAST_S!r}).newestTick() > {before}",
        timeout=8000,
    )
    check(
        "obs_003 an over-budget one-cycle list presents the board's cause, stream unbroken",
        refusal["cause"] == "exceeds link budget"
        and refusal["verdict"] == "exceeds link budget"
        and any("20 kHz" in f for f in refusal["fixes"]),
        refusal,
    )
    page.click(".reject-scrim [data-dismiss]")

    # ── [test->app~obs_003~1] a REFUSED period edit rolls back: the device
    #    keeps streaming the accepted list, so the watched periods (the
    #    panel's labels) and the histories behind them go back with it —
    #    otherwise a 10 ms stream feeds a 0.05 ms-period history and every
    #    sample reads as a gap ──
    installs0_edit = page.evaluate("() => (window.__devmockInstalls || []).length")
    page.evaluate("(paths) => { for (const p of paths) __cockpit.addWatch(p, 200); }", surplus)
    page.wait_for_function(
        f"() => (window.__devmockInstalls || []).length > {installs0_edit}"
        " && __cockpit.store.budgetVerdict === 'accepted'",
        timeout=8000,
    )
    page.evaluate("(paths) => { for (const p of paths) __cockpit.setPeriod(p, 1); }", surplus)
    page.wait_for_selector(".reject-scrim", timeout=8000)
    rolled = page.evaluate(
        """(paths) => ({
             periods: paths.map((p) => __cockpit.store.watched.get(p)?.period_cycles ?? null),
             histories: paths.map((p) => __cockpit.histories.get(p)?.periodCycles ?? null),
             labels: [...document.querySelectorAll('.watch-row')]
               .filter((r) => paths.includes(r.dataset.path))
               .map((r) => r.querySelector('.watch-seg-opt.is-selected')?.dataset.period ?? null),
           })""",
        surplus,
    )
    check(
        "obs_003 a refused period edit rolls the watched list back to what streams",
        all(v == 200 for v in rolled["periods"])
        and all(v == 200 for v in rolled["histories"])
        and rolled["labels"] == ["200"] * len(surplus),
        rolled,
    )
    page.click(".reject-scrim [data-dismiss]")
    page.evaluate(
        """(paths) => { for (const p of paths) {
             __cockpit.forEachWidget(w => w.removeSignal?.(p));
             __cockpit.removeWatch(p);
           } }""",
        surplus + [FAST_S, SLOW_S],
    )
    for wid in (mixed, tid):
        widget_eval(page, wid, "(w) => w.hooks.onRemove(w.cfg.id)")

    # ── picker column resize + collapse (chrome ergonomics; no spec) ──
    rz = page.locator(".picker-resizer").bounding_box()
    w0 = page.locator(".signal-picker").bounding_box()["width"]
    page.mouse.move(rz["x"] + 3, rz["y"] + 200)
    page.mouse.down()
    page.mouse.move(rz["x"] + 143, rz["y"] + 200, steps=5)
    page.mouse.up()
    w1 = page.locator(".signal-picker").bounding_box()["width"]
    check("picker column resizes by its edge", w1 >= w0 + 100, (w0, w1))
    page.click(".picker-collapse")
    wc = page.locator(".signal-picker").bounding_box()["width"]
    check("picker collapses to a rail", wc < 50, wc)
    restart(page)
    wr = page.locator(".signal-picker").bounding_box()["width"]
    check("collapsed state persists", wr < 50, wr)
    page.click(".picker-expand")
    we = page.locator(".signal-picker").bounding_box()["width"]
    check("picker expands to its saved width", abs(we - w1) <= 2, (w1, we))

    # ═══ batch 3: trace appearance + pointed-trace emphasis ═══════════════

    # Full boot: batch 3 must not lean on whatever page state the picker
    # block's reload left behind.
    boot(page)
    sig_a = "app_motorControl_data.channels[0].phaseCurrent_a[0]"
    sig_b = "app_motorControl_data.channels[0].phaseCurrent_a[1]"
    add_plot_with(page, [sig_a, sig_b], 20)
    # A second plot holding sig_a: appearance must render on EVERY widget.
    page.evaluate(
        "(p) => { const w = __cockpit.addWidget({ type: 'plot', signals: [] }); w.addSignal(p); }",
        sig_a,
    )
    page.evaluate("() => __cockpit.commit()")
    wait_for_samples(page, sig_a)
    wait_for_samples(page, sig_b)

    # ── [test->app~views_011~1] style/dots/interp render on every widget ──
    page.evaluate(f"() => __cockpit.appearance.set({sig_a!r}, {{ style: 'dashed', dots: true }})")
    opts = page.evaluate(
        f"""() => {{ const out = [];
          __cockpit.forEachWidget(w => {{ if (!w.traceInfo) return;
            if (!w.cfg.signals.includes({sig_a!r})) return;
            const t = w.traceInfo({sig_a!r});
            out.push({{ dash: t.dash, dots: t.dots }}); }});
          return out; }}"""
    )
    check(
        "views_011 style+dots render on every widget holding the signal",
        len(opts) == 2 and all(o["dash"] == [8, 5] and o["dots"] for o in opts),
        opts,
    )

    # Interpolation: builder identity per mode, with the gap markers (null)
    # still present in the plotted data — no mode bridges a tick-count gap.
    page.wait_for_function(
        f"() => (__cockpit.histories.get({sig_a!r})?.gaps.length || 0) >= 1", timeout=9000
    )
    for mode in ("zoh", "cubic", "linear"):
        page.evaluate(f"() => __cockpit.appearance.set({sig_a!r}, {{ interp: {mode!r} }})")
        state = page.evaluate(
            f"""() => {{ const out = {{ modes: [], hasNull: false }};
              __cockpit.forEachWidget(w => {{ if (!w.traceInfo) return;
                if (!w.cfg.signals.includes({sig_a!r})) return;
                out.modes.push(w.traceInfo({sig_a!r}).interp);
                const [, ys] = w.renderedTables().get({sig_a!r});
                if (ys.some(v => v === null)) out.hasNull = true; }});
              return out; }}"""
        )
        check(
            f"views_011 {mode} interpolation applies and keeps gap markers",
            state["modes"] and all(n == mode for n in state["modes"]) and state["hasNull"],
            state,
        )

    # Monotone cubic never overshoots: the tangent oracle that drives the
    # path's beziers, sampled densely over a step-like run.
    ext = page.evaluate(
        """() => { const x = [0, 1, 2, 3, 4], y = [0, 0, 100, 100, 100];
          let mx = -1e9, mn = 1e9;
          for (let s = 0; s <= 400; s++) {
            const v = __cockpit.interp.evalMonotoneRun(x, y, s / 100);
            mx = Math.max(mx, v); mn = Math.min(mn, v);
          }
          return { mx, mn }; }"""
    )
    check(
        "views_011 monotone cubic never overshoots the samples",
        ext["mx"] <= 100 + 1e-9 and ext["mn"] >= -1e-9,
        ext,
    )

    # Color override: renders wherever the trace color renders; survives a
    # theme switch exactly as chosen while auto colors retint.
    auto_b = page.evaluate(f"() => __cockpit.appearance.resolvedColor({sig_b!r})")
    page.evaluate(f"() => __cockpit.appearance.set({sig_a!r}, {{ color: '#ff0000' }})")
    spread = page.evaluate(
        f"""() => {{ const red = (el) => getComputedStyle(el).backgroundColor === 'rgb(255, 0, 0)';
          const legends = [...document.querySelectorAll(`.widget-legend .legend-entry[title="{sig_a}"] .legend-bar`)];
          const row = document.querySelector(`.watch-row[data-path="{sig_a}"] .legend-bar`);
          return {{ legends: legends.length, legendsRed: legends.every(red), rowRed: row ? red(row) : false }}; }}"""
    )
    check(
        "views_011 color override renders in legends and the watch panel",
        spread["legends"] == 2 and spread["legendsRed"] and spread["rowRed"],
        spread,
    )
    page.evaluate("() => document.documentElement.setAttribute('data-theme', 'graphite')")
    themed = page.evaluate(
        f"""() => ({{ a: __cockpit.appearance.resolvedColor({sig_a!r}),
                      b: __cockpit.appearance.resolvedColor({sig_b!r}) }})"""
    )
    check(
        "views_011 override survives the theme switch; auto retints",
        themed["a"] == "#ff0000" and themed["b"] != auto_b,
        (themed, auto_b),
    )
    page.evaluate("() => document.documentElement.removeAttribute('data-theme')")

    # ── [test->app~views_012~1] pointed-trace emphasis, paused only ──
    page.evaluate("() => __cockpit.timeline.pause()")
    wid3 = page.evaluate(
        "() => { let id = null; __cockpit.forEachWidget(w => {"
        " if (!id && w.renderedTables && w.cfg.signals.length === 2) id = w.cfg.id; });"
        " return id; }"
    )
    tgt_a = require_target_on(page, wid3, sig_a, "views_012 probe found a point near trace A")
    tgt_b = require_target_on(page, wid3, sig_b, "views_012 probe found a point near trace B")
    far_at = far_target_on(page, wid3)
    check("views_012 probe found a point far from both traces", far_at is not None, far_at)
    if far_at is None:
        far_at = [10, 10]  # off-canvas; the probe check above already failed
    pointed_of = (
        "() => { let p = null; __cockpit.forEachWidget(w => { if (w.pointed) p = w.pointed; }); return p; }"
    )

    def wait_pointed(value):
        expr = "null" if value is None else repr(value)
        page.wait_for_function(
            f"() => {{ let p = null; __cockpit.forEachWidget(w => {{ if (w.pointed) p = w.pointed; }});"
            f" return p === {expr}; }}",
            timeout=3000,
        )

    widths_of = (
        """(id) => { let out = null;
          __cockpit.forEachWidget(w => { if (w.cfg.id === id && w.traceInfo)
            out = w.cfg.signals.map(p => w.traceInfo(p).widthPx); });
          return out; }"""
    )
    page.mouse.move(*tgt_a["at"])
    wait_pointed(sig_a)
    widths = page.evaluate(widths_of, wid3)
    marked = page.evaluate(
        f"""() => {{ const r = document.querySelector('.readout-row--pointed');
          return r ? r.dataset.path : null; }}"""
    )
    check(
        "views_012 pointing thickens the trace and marks its readout row",
        widths == [3.0, 1.5] and marked == sig_a,
        (widths, marked),
    )
    page.mouse.move(*tgt_b["at"])
    wait_pointed(sig_b)
    widths = page.evaluate(widths_of, wid3)
    marked = page.evaluate(
        "() => document.querySelector('.readout-row--pointed')?.dataset.path || null"
    )
    check(
        "views_012 moving nearer another trace transfers the emphasis",
        widths == [1.5, 3.0] and marked == sig_b,
        (widths, marked),
    )
    page.mouse.move(*far_at)
    wait_pointed(None)
    widths = page.evaluate(widths_of, wid3)
    check("views_012 nothing within 40 px clears the emphasis", widths == [1.5, 1.5], widths)
    page.evaluate("() => __cockpit.timeline.resume()")
    page.mouse.move(*tgt_a["at"])
    page.wait_for_timeout(120)  # a few rAFs: live mode must stay unemphasized
    live_pointed = page.evaluate(pointed_of)
    check("views_012 live mode never emphasizes", live_pointed is None, live_pointed)
    page.mouse.move(10, 10)

    # ── persistence: appearance restores, emphasis leaves no trace ──
    restart(page)
    restored = page.evaluate(f"() => __cockpit.appearance.of({sig_a!r})")
    check(
        "views_011 appearance persists across restart",
        restored["color"] == "#ff0000" and restored["style"] == "dashed" and restored["dots"],
        restored,
    )
    base_widths = page.evaluate(
        """() => { const out = [];
          __cockpit.forEachWidget(w => { if (w.traceInfo)
            out.push(...w.cfg.signals.map(p => w.traceInfo(p).widthPx)); });
          return out; }"""
    )
    check(
        "views_012 emphasis is transient — base stroke widths after restart",
        all(w == 1.5 for w in base_widths),
        base_widths,
    )

    # ═══ batch 4: hide-const, group collapse, session restore, prefs ═══

    # ── [test->app~obs_006~1] the exclusion narrows to writable ∩ matches ──
    fresh_boot(page)
    page.wait_for_function("() => document.querySelectorAll('.signal-row').length > 0")
    page.fill(".picker-search input", "IO_bridge")
    page.wait_for_function(
        "() => __cockpit.store.signals.length > 0"
        " && __cockpit.store.signals.every(s => s.path.includes('IO_bridge'))"
    )
    both = page.evaluate("() => __cockpit.store.signals.length")
    page.click("[data-hideconst]")
    page.wait_for_function("() => __cockpit.store.signals.every(s => !s.readonly)")
    writable_only = page.evaluate("() => __cockpit.store.signals.length")
    check(
        "obs_006 exclusion presents exactly the writable matches",
        both == 14 and writable_only == 9,
        (both, writable_only),
    )
    # Disabling restores the read-only matches (the wait is the assert).
    page.click("[data-hideconst]")
    page.wait_for_function(f"() => __cockpit.store.signals.length === {both}")

    # ── [test->app~obs_006~1] a watched signal hidden by the exclusion keeps
    #    its watch-panel row ──
    page.fill(".picker-search input", "*")  # match-all (an empty fill fires no event)
    page.wait_for_function("() => __cockpit.store.signals.length > 20")
    page.evaluate("() => __cockpit.addWatch('IO_bridge_channelConfig.deadtime_ns', 200)")
    page.wait_for_function(
        "() => document.querySelector('.watch-panel')?.textContent.includes('deadtime_ns')"
    )
    page.click("[data-hideconst]")
    page.wait_for_function(
        "() => !document.querySelector('.signal-row[data-path=\"IO_bridge_channelConfig.deadtime_ns\"]')"
    )
    check(
        "obs_006 watched hidden signal stays watched with its panel row",
        page.evaluate("() => __cockpit.store.watched.has('IO_bridge_channelConfig.deadtime_ns')")
        and page.evaluate(
            "() => document.querySelector('.watch-panel').textContent.includes('deadtime_ns')"
        ),
    )
    page.click("[data-hideconst]")
    page.evaluate("() => __cockpit.removeWatch('IO_bridge_channelConfig.deadtime_ns')")

    # ── picker group collapse (chrome ergonomics; persisted; search-stable) ──
    page.wait_for_selector('.picker-group[data-group="IO_bridge_channelConfig"]')
    page.click('.picker-group[data-group="IO_bridge_channelConfig"]')
    collapsed_now = page.evaluate(
        "() => !document.querySelector('.signal-row[data-path^=\"IO_bridge_channelConfig\"]')"
        " && document.querySelector('.picker-group--collapsed .picker-group-count')?.textContent === '5'"
    )
    check("picker group collapses on header click with a hidden-row count", collapsed_now)
    page.fill(".picker-search input", "phase")
    page.wait_for_function("() => __cockpit.store.signals.some(s => s.path.includes('phaseCurrent_a'))")
    check(
        "picker collapsed group stays collapsed during search",
        page.evaluate(
            "() => !document.querySelector('.signal-row[data-path^=\"IO_bridge_channelConfig\"]')"
            " && !!document.querySelector('.picker-group--collapsed[data-group=\"IO_bridge_channelConfig\"]')"
        ),
    )
    page.wait_for_timeout(600)  # prefs debounce
    restart(page, wait_js="() => __cockpit.store.gate === 'matched'", timeout=8000)
    page.wait_for_selector('.picker-group[data-group="IO_bridge_channelConfig"]')
    check(
        "picker collapsed set persists across restart",
        page.evaluate(
            "() => !!document.querySelector('.picker-group--collapsed[data-group=\"IO_bridge_channelConfig\"]')"
        ),
    )
    page.click('.picker-group[data-group="IO_bridge_channelConfig"]')  # expand again

    # ── collapse-all / expand-all (chrome ergonomics, unspecced — untagged) ──
    page.fill(".picker-search input", "phase")
    page.wait_for_function("() => document.querySelector('.picker-results').textContent !== ''")
    page.click("[data-collapseall]")
    check(
        "picker collapse-all collapses every presented group (during search)",
        page.evaluate(
            "() => !document.querySelector('.signal-row')"
            " && document.querySelectorAll('.picker-group--collapsed').length"
            "    === document.querySelectorAll('.picker-group').length"
            " && document.querySelector('[data-collapseall]').textContent === 'expand all'"
        ),
    )
    page.fill(".picker-search input", "*")  # match-all glob clears the narrowing
    # The narrowed render already shows three groups: wait for the full one.
    page.wait_for_function("() => document.querySelectorAll('.picker-group').length > 5")
    page.click("[data-collapseall]")  # not everything collapsed yet → collapse all
    page.wait_for_function(
        "() => document.querySelector('[data-collapseall]').textContent === 'expand all'"
    )
    page.click('.picker-group[data-group="IO_bridge_channelConfig"]')
    check(
        "picker per-group expand composes; the button returns to collapse all",
        page.evaluate(
            "() => document.querySelectorAll('.signal-row').length === 5"
            " && document.querySelector('[data-collapseall]').textContent === 'collapse all'"
        ),
    )
    page.click("[data-collapseall]")  # collapse the reopened group again
    page.click("[data-collapseall]")  # all collapsed now → expand-all restores
    check(
        "picker expand-all restores every group",
        page.evaluate(
            "() => document.querySelectorAll('.picker-group--collapsed').length === 0"
            " && document.querySelectorAll('.signal-row').length > 20"
            " && document.querySelector('[data-collapseall]').textContent === 'collapse all'"
        ),
    )

    # ── [test->app~views_011~1] explicit solid beats the overflow dash ──
    fresh_boot(page)
    seven = [
        VEL_M,
        VEL_S,
        "app_motorControl_data.channels[0].mechanicalAngle_rad",
        "app_motorControl_data.channels[0].busCurrent",
        "app_motorControl_data.channels[0].duty[0]",
        "app_motorControl_data.channels[0].duty[1]",
        "task1msRuns",
    ]
    add_plot_with(page, seven, 200)
    dash_state = (
        "() => { let d = null; __cockpit.forEachWidget(w => { if (!w.traceInfo) return;"
        "  if (!w.cfg.signals.includes('task1msRuns')) return;"
        "  const t = w.traceInfo('task1msRuns');"
        "  d = Boolean(t.dash && t.dash.length); }); return d; }"
    )
    check("views_011 the 7th slot dashes by default (overflow)", page.evaluate(dash_state) is True)
    page.click(".plot-widget [data-axesconfig]")
    # The appearance editor renders per-row, expanded via the row's swatch.
    page.click('.axes-popover .axes-row[data-path="task1msRuns"] [data-appearance]')
    page.wait_for_selector(".axes-appearance")
    seg_selected = page.evaluate(
        """() => { const ed = [...document.querySelectorAll('.axes-appearance')]
             .find(e => e.dataset.path === 'task1msRuns');
           return ed?.querySelector('[data-style].is-selected')?.dataset.style; }"""
    )
    check("views_011 popover style seg shows the effective (dashed) style", seg_selected == "dashed", seg_selected)
    page.keyboard.press("Escape")
    page.evaluate("() => __cockpit.appearance.set('task1msRuns', { style: 'solid' })")
    # Explicit solid overrides the overflow dash (the wait is the assert).
    page.wait_for_function(f"() => ({dash_state})() === false")
    page.wait_for_timeout(600)
    restart(page, load_elf=True, wait_js="() => document.querySelectorAll('.plot-widget').length > 0")
    check("views_011 explicit solid survives restart", page.evaluate(dash_state) is False)

    # ── [test->app~arch_001~1] a UI reload reattaches to the core's live
    #    session (the devmock's get_status stands in for it): no reconnect,
    #    the watched stream renders, the ELF's signals resolve ──
    fresh_boot(page)
    page.evaluate("() => __cockpit.api.connect('COM8')")  # saves the port a cold boot would redial
    page.evaluate("() => __cockpit.addWatch('task1msRuns', 200)")
    wait_for_samples(page, "task1msRuns", min_points=1)
    page.wait_for_timeout(600)  # prefs debounce
    page.reload()
    page.wait_for_function("() => window.__cockpit !== undefined")
    page.wait_for_function(
        "() => __cockpit.store.gate === 'matched'"
        " && (__cockpit.histories.get('task1msRuns')?.ticks.length || 0) > 0",
        timeout=8000,
    )
    reattached = page.evaluate(
        """() => ({
          connects: window.__devmockConnects || 0,
          port: __cockpit.store.connection.port,
          watched: __cockpit.store.watched.has('task1msRuns'),
        })"""
    )
    check(
        "arch_001 reload reattaches to the live session without reconnecting",
        reattached == {"connects": 0, "port": "COM8", "watched": True},
        reattached,
    )
    resolved = page.evaluate(
        "() => __cockpit.api.listSignals('task1msRuns').then(s => s.map(x => [x.path, x.kind]))"
    )
    check(
        "arch_001 reload: the watched stream renders and the ELF's signals resolve",
        ["task1msRuns", "u32"] in resolved,
        resolved,
    )

    # ── [test->app~arch_002~1] session restore: cold boot, full return ──
    page.evaluate("() => localStorage.clear()")
    coldboot = URL.replace("state=matched", "state=coldboot")
    page.goto(coldboot)
    page.wait_for_function("() => window.__cockpit !== undefined")
    page.wait_for_function("() => __cockpit.store.ports.length > 0")
    check(
        "arch_002 cold boot without saved context lands in the manual state",
        page.evaluate("() => __cockpit.store.connection.state") == "disconnected"
        and page.locator(".conn-picker").count() == 1,
    )
    page.evaluate("() => __cockpit.api.connect('COM8')")
    page.wait_for_function("() => __cockpit.store.connection.state === 'connected'")
    page.evaluate("() => __cockpit.api.loadElf('mock.elf')")
    page.wait_for_function("() => __cockpit.store.gate === 'matched'")
    page.evaluate("() => __cockpit.api.listSignals('')")
    page.wait_for_function("() => __cockpit.store.signals.length > 0")
    page.evaluate("() => __cockpit.addWatch('task1msRuns', 200)")
    page.wait_for_function("() => (window.__devmockInstalls || []).length >= 1", timeout=5000)
    page.wait_for_timeout(600)  # prefs debounce
    page.goto(coldboot)
    page.wait_for_function("() => window.__cockpit !== undefined")
    page.wait_for_function(
        "() => __cockpit.store.gate === 'matched'"
        " && __cockpit.store.watched.has('task1msRuns')"
        " && (window.__devmockInstalls || []).length >= 1",
        timeout=8000,
    )
    check(
        "arch_002 relaunch reconnects, reloads, and reinstalls without user action",
        page.evaluate("() => __cockpit.store.connection.port") == "COM8"
        and page.evaluate("() => Boolean(__cockpit.store.elf.buildId)"),
    )

    # ── [test->app~arch_002~1] fallbacks: absent port / unreadable ELF ──
    page.goto(URL.replace("state=matched", "state=coldboot-noport"))
    page.wait_for_function("() => window.__cockpit !== undefined")
    page.wait_for_function("() => Boolean(__cockpit.store.elf.buildId)", timeout=8000)
    check(
        "arch_002 saved port absent: port selection offered, ELF restored",
        page.evaluate("() => __cockpit.store.connection.state") == "disconnected"
        and page.locator(".conn-picker").count() == 1,
    )
    page.goto(URL.replace("state=matched", "state=badelf"))
    page.wait_for_function("() => window.__cockpit !== undefined")
    page.wait_for_function("() => __cockpit.store.connection.state === 'connected'", timeout=8000)
    check(
        "arch_002 saved ELF unreadable: load action offered, port connected",
        page.evaluate("() => __cockpit.store.gate") == "no-elf",
    )

    # ── view prefs (theme, log collapse) reapply — unspecced chrome, no tag ──
    page.goto(URL)
    page.wait_for_function("() => window.__cockpit !== undefined")
    page.click('[data-theme-pick="graphite"]')
    page.click('[data-log="collapse"]')
    page.wait_for_timeout(600)
    page.reload()
    page.wait_for_function("() => window.__cockpit !== undefined")
    check(
        "view prefs (theme, log collapse) reapply at launch",
        page.evaluate("() => document.documentElement.dataset.theme") == "graphite"
        and page.locator(".log-pane--collapsed").count() == 1,
    )
    page.click('[data-theme-pick="warm"]')
    page.click('[data-log="collapse"]')

    # ═══ batch 5 (#22): the free layout canvas — snap, stack, raise, migrate ═══

    fresh_boot(page)
    add_plot_with(page, ["task1msRuns"])
    page.wait_for_selector(".plot-widget")

    # ── [test->app~views_004~1] positionless widgets stack vertically ──
    page.evaluate("() => __cockpit.addWidget({ type: 'plot', signals: [] })")
    geo = page.evaluate(
        "() => { const g = []; __cockpit.forEachWidget(w =>"
        " g.push({ x: w.cfg.x, y: w.cfg.y, w: w.cfg.w, h: w.cfg.h })); return g; }"
    )
    check(
        "views_004 default placement stacks vertically on the lattice",
        len(geo) == 2
        and geo[0]["x"] == geo[1]["x"]
        and geo[1]["y"] >= geo[0]["y"] + geo[0]["h"]
        and all(v % 50 == 0 for g in geo for v in g.values()),
        geo,
    )

    # ── [test->app~views_004~1] header drag moves anywhere, snapped 50 px ──
    ids = page.evaluate(
        "() => { const out = []; __cockpit.forEachWidget(w => out.push(w.cfg.id)); return out; }"
    )
    wid_a, wid_b = ids[0], ids[1]
    head = page.locator(f"[data-widget-id='{wid_b}'] .widget-head").bounding_box()
    page.mouse.move(head["x"] + head["width"] / 2, head["y"] + 10)
    page.mouse.down()
    page.mouse.move(head["x"] + head["width"] / 2 + 137, head["y"] + 10 - 213, steps=6)
    page.mouse.up()
    moved = widget_eval(page, wid_b, "(w) => ({ x: w.cfg.x, y: w.cfg.y })")
    check(
        "views_004 header drag moves the widget onto the lattice",
        moved == {"x": geo[1]["x"] + 150, "y": geo[1]["y"] - 200},
        (geo[1], moved),
    )

    # ── [test->app~views_004~1] widgets overlap; pointerdown raises to front ──
    grid_box = page.locator(".widget-grid").bounding_box()
    overlap_owner = (
        "() => { const g = document.querySelector('.widget-grid');"
        " const r = g.getBoundingClientRect();"
        " const el = document.elementFromPoint(r.left + 400 - g.scrollLeft, r.top + 300 - g.scrollTop);"
        " return el?.closest('.widget')?.dataset.widgetId || null; }"
    )
    check(
        "views_004 overlap region belongs to the raised (dragged) widget",
        page.evaluate(overlap_owner) == wid_b,
        page.evaluate(overlap_owner),
    )
    # Click widget A's visible head strip (above B's top edge) to raise it.
    page.mouse.move(grid_box["x"] + 400, grid_box["y"] + 70)
    page.mouse.down()
    page.mouse.up()
    check(
        "views_004 pointerdown raises the back widget to the front",
        page.evaluate(overlap_owner) == wid_a,
        page.evaluate(overlap_owner),
    )

    # ── [test->app~views_004~1] corner resize snaps BOTH extents to 50 px ──
    hb = page.locator(f"[data-widget-id='{wid_a}'] .resize-handle").bounding_box()
    page.mouse.move(hb["x"] + 6, hb["y"] + 6)
    page.mouse.down()
    page.mouse.move(hb["x"] + 6 + 63, hb["y"] + 6 + 88, steps=4)
    page.mouse.up()
    sized = widget_eval(page, wid_a, "(w) => ({ w: w.cfg.w, h: w.cfg.h })")
    check(
        "views_004 corner resize snaps width and height to the lattice",
        sized == {"w": geo[0]["w"] + 50, "h": geo[0]["h"] + 100},
        (geo[0], sized),
    )

    # ── [test->app~views_004~1] restart restores geometry + stacking exactly ──
    geo_before = widget_cfgs(page, ["x", "y", "w", "h", "z"])
    restart(page, load_elf=True, wait_js="() => document.querySelectorAll('.widget').length === 2")
    geo_after = widget_cfgs(page, ["x", "y", "w", "h", "z"])
    check(
        "views_004 restart restores positions, sizes, and stacking",
        geo_before == geo_after,
        (geo_before, geo_after),
    )

    # ── [test->app~views_004~1] flow-grid snapshots migrate to the canvas ──
    page.evaluate(
        """() => { localStorage.clear();
          localStorage.setItem('cockpit.config.v1', JSON.stringify({
            'cockpit.workspace.v1': {
              widgets: [
                { type: 'plot', id: 'w1', signals: [], w: 2, hpx: 340 },
                { type: 'table', id: 'w2', signals: [], w: 1, hpx: 263 },
                { type: 'plot', id: 'w3', signals: [], x: 100, y: 50, w: 800, h: 350 },
              ],
              watched: [], colors: null, appearance: null } })); }"""
    )
    restart(page, wait_js="() => document.querySelectorAll('.widget').length === 3")
    mig = widget_cfgs(page, ["x", "y", "w", "h", "hpx"])
    check(
        "views_004 flow cfgs migrate to the stack; canvas cfgs pass through",
        mig == [
            {"id": "w1", "x": 50, "y": 50, "w": 900, "h": 350, "hpx": None},
            {"id": "w2", "x": 50, "y": 450, "w": 450, "h": 250, "hpx": None},
            {"id": "w3", "x": 100, "y": 50, "w": 800, "h": 350, "hpx": None},
        ],
        mig,
    )
    rewritten = page.evaluate(
        "() => JSON.parse(localStorage.getItem('cockpit.config.v1'))['cockpit.workspace.v1'].widgets"
    )
    check(
        "views_004 migrated snapshot persists in the canvas shape",
        all(("x" in w) and ("hpx" not in w) for w in rewritten),
        rewritten,
    )

    # ═══ batch 6 (#23): enum string display — the value rendering table ═══

    fresh_boot(page)

    # ── [test->app~views_013~1] the rendering table, row by row ──
    fv = page.evaluate(
        """async () => {
          const { formatValue } = await import('./js/workspace/plotwidget.js');
          const enums = [[0, 'IDLE'], [2, 'FAULT']];
          return {
            named: formatValue(2, 'enum', enums),
            unnamed: formatValue(1, 'enum', enums),   // value with no enumerator
            bare: formatValue(1, 'enum', undefined),  // no enumerators resolved
            rounded: formatValue(1.9, 'enum', enums), // decoded floats round first
            boolT: formatValue(1, 'bool'),
            boolF: formatValue(0, 'bool'),
            integer: formatValue(42.0, 'u32'),
            floatSmall: formatValue(3.14159, 'f32'),
            floatBig: formatValue(1234.5678, 'f32'),
          }; }"""
    )
    check(
        "views_013 enum value with a resolved name renders the name",
        fv["named"] == "FAULT" and fv["rounded"] == "FAULT",
        fv,
    )
    check(
        "views_013 enum value with no enumerator renders the whole number",
        fv["unnamed"] == "1" and fv["bare"] == "1",
        fv,
    )
    check(
        "views_013 bool/integer/float rows render per the table",
        fv["boolT"] == "true"
        and fv["boolF"] == "false"
        and fv["integer"] == "42"
        and fv["floatSmall"] == "3.1416"
        and fv["floatBig"] == "1234.6",
        fv,
    )

    # ── [test->app~views_013~1] the name renders in all three surfaces ──
    enum_sig = ENUM_S
    add_plot_with(page, [enum_sig], period=200)
    wait_for_samples(page, enum_sig, 5)
    # Watch panel row (views_010's surface); the cell refreshes at batch rate,
    # so wait for the next refresh rather than racing it.
    page.wait_for_function(
        f"""() => (document.querySelector(".watch-row[data-path='{enum_sig}'] [data-value]")
          ?.textContent || "").startsWith("AS5048_")""",
        timeout=5000,
    )
    panel_val = page.locator(
        f".watch-row[data-path='{enum_sig}'] [data-value]"
    ).inner_text()
    check(
        "views_013 watch panel renders the enumerator name",
        panel_val.startswith("AS5048_"),
        panel_val,
    )
    # Value table cell (views_006's surface), keeping its enum accent class.
    page.evaluate(
        f"""() => {{ const t = __cockpit.addWidget({{ type: 'table', signals: [] }});
          t.addSignal({enum_sig!r}); }}"""
    )
    page.evaluate("() => __cockpit.forEachWidget(w => w.refresh())")
    cell = page.evaluate(
        """() => { const td = document.querySelector('.value-table td.col-value');
          return { text: td.textContent, enumClass: td.classList.contains('value--enum') }; }"""
    )
    check(
        "views_013 value table renders the enumerator name with its accent",
        cell["text"].startswith("AS5048_") and cell["enumClass"],
        cell,
    )
    # Cursor readout (views_005's surface), at the newest sampled tick — on
    # the widget that HOLDS the enum signal (DOM order varies), waiting for
    # its row to render (reads between batch re-renders race the content).
    enum_wid = page.evaluate(
        f"""() => {{ let id = null; __cockpit.forEachWidget(w => {{
          if (w.renderedTables && w.cfg.signals.includes({enum_sig!r})) id = w.cfg.id; }});
          return id; }}"""
    )
    check("views_013 a plot holds the enum signal", enum_wid is not None, enum_wid)
    page.evaluate(
        f"() => __cockpit.setCursorTick(__cockpit.histories.get({enum_sig!r}).newestTick())"
    )
    page.wait_for_function(
        f"""() => (document.querySelector(
          "[data-widget-id='{enum_wid}'] .cursor-readout .readout-row[data-path='{enum_sig}'] .readout-value")
          ?.textContent || "").startsWith("AS5048_")""",
        timeout=5000,
    )
    readout = page.locator(f"[data-widget-id='{enum_wid}'] .cursor-readout").inner_text()
    check(
        "views_013 cursor readout renders the enumerator name",
        "AS5048_" in readout,
        readout[:120],
    )
    page.evaluate("() => __cockpit.clearCursor()")

    # ── [test->app~views_013~1] enumerators survive restart via the snapshot ──
    page.wait_for_timeout(700)  # let the watched-list persist debounce settle
    boot(page)
    page.wait_for_function(
        f"() => (__cockpit.histories.get({enum_sig!r})?.ticks.length || 0) >= 3",
        timeout=8000,
    )
    panel_val = page.locator(
        f".watch-row[data-path='{enum_sig}'] [data-value]"
    ).inner_text()
    check(
        "views_013 restored watch renders the name from the snapshot's enumerators",
        panel_val.startswith("AS5048_"),
        panel_val,
    )

    # ── [test->app~views_013~1] a pre-enum snapshot heals on connect: the
    #    watched entry carries kind but NO enumerators, and the arriving
    #    signal list refreshes the meta so names appear ──
    page.evaluate(
        f"""() => {{ localStorage.clear();
          localStorage.setItem('cockpit.config.v1', JSON.stringify({{
            'cockpit.workspace.v1': {{
              widgets: [],
              watched: [{{ path: {enum_sig!r}, period_ms: 10, size: 1, kind: 'enum' }}],
              colors: null, appearance: null }} }})); }}"""
    )
    boot(page)
    page.wait_for_function(
        f"""() => (document.querySelector(".watch-row[data-path='{enum_sig}'] [data-value]")
          ?.textContent || "").startsWith("AS5048_")""",
        timeout=8000,
    )
    healed = page.locator(
        f".watch-row[data-path='{enum_sig}'] [data-value]"
    ).inner_text()
    check(
        "views_013 enum-less old snapshot heals when the signal list arrives",
        healed.startswith("AS5048_"),
        healed,
    )
    # The same snapshot predates cycle-index periods: its period_ms of 10
    # restores as 200 cycles, the 10 ms option (app~views_010).
    migrated = page.evaluate(
        f"""() => ({{
          cycles: __cockpit.store.watched.get({enum_sig!r})?.period_cycles,
          seg: !!document.querySelector(
            ".watch-row[data-path='{enum_sig}'] [data-period='200'].is-selected"),
        }})"""
    )
    check(
        "views_010 a legacy period_ms snapshot restores as cycles",
        migrated["cycles"] == 200 and migrated["seg"],
        migrated,
    )


    # ═══ batch 7 (#21): perf round — FPS readout, trace decimation, culling ═══

    # ── the render-perf cell (unspecced chrome) reports real frames ──
    page.wait_for_function(
        "() => /fps/.test(document.querySelector('[data-perf-cell]')?.textContent || '')",
        timeout=5000,
    )
    check(
        "perf cell reports fps and worst frame",
        "worst" in page.locator("[data-perf-cell]").inner_text(),
        page.locator("[data-perf-cell]").inner_text(),
    )

    # ── [test->app~views_014~1] dense trace: ≤2 rendered points per pixel
    #    column, every column's extent equal to the raw extent, a
    #    single-sample spike preserved ──
    dense_sig = "task1msRuns"
    dense_id = add_plot_with(page, [dense_sig], 20)
    # Deterministic dense history: 10 000 samples @1 ms seeded AT the live
    # edge (the devmock stream keeps moving globalNewest, so the seed anchors
    # to it and the live window lands exactly on the synthetic span). One
    # spike at base+6000.
    base = page.evaluate(
        f"""() => {{
          const newest = [...__cockpit.histories.values()]
            .reduce((n, h) => Math.max(n, h.newestTick() ?? 0), 0);
          const base = Math.ceil(newest) + 1;
          const h = __cockpit.histories.get({dense_sig!r});
          h.clear();
          const pts = [];
          for (let t = 0; t <= 9999; t++) {{
            pts.push([base + t, t === 6000 ? 99 : Math.sin(t / 37)]);
          }}
          h.append(pts);
          __cockpit.timeline.setSpan(10000);
          __cockpit.forEachWidget(w => w.refresh());
          return base;
        }}"""
    )
    dec = page.evaluate(
        f"""() => {{
          let out = null;
          __cockpit.forEachWidget(w => {{
            if (w.cfg.id !== {dense_id!r} || !w.renderedTables) return;
            const [xs, ys] = w.renderedTables().get({dense_sig!r});
            const host = w.el.querySelector('.trace-host');
            const cols = Math.round(host.getBoundingClientRect().width *
                                    (window.devicePixelRatio || 1));
            const [t0, t1] = w.window;
            const colMs = (t1 - t0) / cols;
            const perCol = new Map();
            let n = 0, min = Infinity, max = -Infinity, spike = false;
            for (let i = 0; i < xs.length; i++) {{
              const v = ys[i];
              if (v === null || v === undefined) continue;
              n++;
              const c = Math.floor((xs[i] - t0) / colMs);
              perCol.set(c, (perCol.get(c) || 0) + 1);
              if (v < min) min = v;
              if (v > max) max = v;
              if (v === 99) spike = true;
            }}
            out = {{ n, worstCol: Math.max(...perCol.values()), min, max, spike, cols,
                     drew: Boolean(w.gl && w.gl.drawCount > 0 && w.gl.alive()) }};
          }});
          return out;
        }}"""
    )
    check(
        "views_014 dense trace renders at most two points per pixel column",
        dec and dec["worstCol"] <= 2 and dec["n"] < 10000 and dec["drew"],
        dec,
    )
    check(
        "views_014 decimated extent equals the raw extent, spike preserved",
        dec and dec["spike"] and dec["max"] == 99 and abs(dec["min"] - (-1)) < 0.01,
        dec,
    )

    # ── [test->app~views_014~1] paused zoom below two samples per column
    #    renders every raw sample ──
    page.evaluate("() => __cockpit.timeline.pause()")
    page.evaluate(f"() => __cockpit.timeline.selectRange({base} + 5900, {base} + 6100)")
    sparse = page.evaluate(
        f"""() => {{
          const lo = {base} + 5900, hi = {base} + 6100;
          let out = null;
          __cockpit.forEachWidget(w => {{
            if (w.cfg.id !== {dense_id!r} || !w.renderedTables) return;
            const [xs, ys] = w.renderedTables().get({dense_sig!r});
            let n = 0, spike = false;
            for (let i = 0; i < xs.length; i++) {{
              if (ys[i] === null || ys[i] === undefined) continue;
              if (xs[i] >= lo && xs[i] <= hi) n++;
              if (ys[i] === 99) spike = true;
            }}
            const h = __cockpit.histories.get({dense_sig!r});
            let raw = 0;
            for (const t of h.ticks) if (t >= lo && t <= hi) raw++;
            out = {{ n, raw, spike }};
          }});
          return out;
        }}"""
    )
    check(
        "views_014 paused sparse zoom renders every raw sample",
        sparse and sparse["n"] == sparse["raw"] and sparse["spike"],
        sparse,
    )
    page.evaluate("() => __cockpit.timeline.resume()")

    # ── [test->app~views_014~1] non-finite samples never poison a column's
    #    extent: NaNs are skipped for min/max, an all-NaN dense column emits
    #    nothing, and the finite extent (a spike beside NaNs) is preserved ──
    nan_dec = page.evaluate(
        """async () => {
          const { decimateTable } = await import('./js/workspace/decimate.js');
          const xs = [], ys = [];
          for (let t = 0; t < 1000; t++) {
            xs.push(t);
            let v = Math.sin(t / 9);
            if (t >= 50 && t <= 54) v = NaN;     // NaNs beside the spike
            if (t === 55) v = 42;                 // global max
            if (t >= 200 && t <= 209) v = NaN;    // one all-NaN column
            ys.push(v);
          }
          const [oxs, oys] = decimateTable(xs, ys, 0, 1000, 100); // 10/column
          const finite = oys.filter(v => v !== null && Number.isFinite(v));
          const rawFiniteMin = Math.min(...ys.filter(Number.isFinite));
          return {
            hasNaN: oys.some(v => v !== null && !Number.isFinite(v)),
            max: Math.max(...finite),
            minOk: Math.abs(Math.min(...finite) - rawFiniteMin) < 1e-12,
            nanColEmpty: !oxs.some((x, i) => x >= 200 && x < 210),
            bounded: finite.length <= 200,
          };
        }"""
    )
    check(
        "views_014 NaN samples don't poison the rendered extent",
        nan_dec
        and not nan_dec["hasNaN"]
        and nan_dec["max"] == 42
        and nan_dec["minOk"]
        and nan_dec["nanColEmpty"]
        and nan_dec["bounded"],
        nan_dec,
    )

    # cleanup: strip the probe signal so the final checks see a stable canvas
    page.evaluate(
        f"""() => {{
          let target = null;
          __cockpit.forEachWidget(w => {{ if (w.cfg.id === {dense_id!r}) target = w; }});
          if (target) target.cfg.signals.slice().forEach(p => target.removeSignal(p));
          __cockpit.removeWatch({dense_sig!r});
        }}"""
    )

    # ═══ batch 8: WebGL renderer plumbing ═══

    # The batch's scratch plots watch an explicitly-seeded signal — no
    # dependence on whichever watch an earlier batch left first in the map.
    page.evaluate("() => __cockpit.addWatch('task1msRuns', 200)")
    wait_for_samples(page, "task1msRuns", 5)

    # ── GL context loss/restore: the widget rebuilds its programs and
    #    redraws from the CPU-side tables; nothing else notices ──
    survived = page.evaluate(
        """() => new Promise((resolve) => {
          let w0 = null;
          __cockpit.forEachWidget(w => { if (!w0 && w.gl) w0 = w; });
          if (!w0) { resolve({ ok: false, why: 'no gl widget' }); return; }
          const glt = w0.gl;
          const ext = glt.gl.getExtension('WEBGL_lose_context');
          const before = glt.drawCount;
          ext.loseContext();
          setTimeout(() => {
            ext.restoreContext();
            setTimeout(() => resolve({
              ok: glt.contextLosses === 1 && glt.drawCount > before,
              losses: glt.contextLosses, before, after: glt.drawCount,
            }), 300);
          }, 100);
        })"""
    )
    check("glrender context loss restores and redraws", survived["ok"], survived)

    # ── a plot created while PAUSED must draw immediately (attach-time
    #    refresh + paused self-heal), and hovering it must still move the
    #    app-wide shared cursor ──
    paused_add = page.evaluate(
        """() => {
          __cockpit.timeline.pause();
          const p = 'task1msRuns';
          const w = __cockpit.addWidget({ type: 'plot', signals: [] });
          w.addSignal(p);
          const out = {
            drew: Boolean(w.gl && w.gl.alive() && w.gl.drawCount > 0),
            axes: w.el.querySelector('.y-axis--left').children.length > 0,
            id: w.cfg.id,
          };
          // Shared cursor from a renderer-independent path: simulate a hover.
          const canvas = w.el.querySelector('.plot-canvas');
          const r = canvas.getBoundingClientRect();
          canvas.dispatchEvent(new PointerEvent('pointermove',
            { clientX: r.left + r.width / 2, clientY: r.top + 10, bubbles: true }));
          out.cursorSet = __cockpit.cursor.tick !== null;
          __cockpit.timeline.resume();
          const path = w.cfg.signals[0];
          w.removeSignal(path);
          __cockpit.forEachWidget(x => { if (x.cfg.id === out.id) x.hooks.onRemove(out.id); });
          return out;
        }"""
    )
    check(
        "views_004 plot added while paused draws at once, cursor unaffected",
        paused_add["drew"] and paused_add["axes"] and paused_add["cursorSet"],
        paused_add,
    )

    # ── non-finite samples break a dashed run instead of poisoning its arc:
    #    geometry on both sides of a NaN, no NaN in any vertex buffer,
    #    per-side arcs restarting at 0 ──
    nan_geo = page.evaluate(
        """async () => {
          const { buildTraceGeometry } = await import('./js/workspace/glrender.js');
          const xs = [], ys = [];
          for (let t = 0; t <= 100; t++) { xs.push(t); ys.push(t === 50 ? NaN : Math.sin(t / 5)); }
          const geo = buildTraceGeometry(xs, ys, x => x * 4, y => 50 - y * 20, 'linear', 1, true);
          const arcsOk = geo.runs.every(r => r.verts[2] === 0);
          let hasNaN = false;
          for (const r of geo.runs) for (const v of r.verts) if (!Number.isFinite(v)) hasNaN = true;
          for (const v of geo.dots) if (!Number.isFinite(v)) hasNaN = true;
          return { runs: geo.runs.length,
                   left: geo.runs[0]?.verts.length / 3, right: geo.runs[1]?.verts.length / 3,
                   arcsOk, hasNaN, dots: geo.dots.length / 2 };
        }"""
    )
    check(
        "glrender NaN splits the run — geometry on both sides, clean arcs",
        nan_geo["runs"] == 2 and nan_geo["left"] == 50 and nan_geo["right"] == 50
        and nan_geo["arcsOk"] and not nan_geo["hasNaN"] and nan_geo["dots"] == 100,
        nan_geo,
    )

    # ── [test->app~views_011~1] zoh renders a STEP: hold at the previous
    #    value until the next sample's x, then the riser ──
    zoh_pts = page.evaluate(
        """async () => {
          const { buildTraceGeometry } = await import('./js/workspace/glrender.js');
          const geo = buildTraceGeometry([0, 10], [0, 5], x => x, y => y, 'zoh', 1, false);
          const v = geo.runs[0]?.verts || [];
          const pts = [];
          for (let k = 0; k + 2 < v.length; k += 3) pts.push([v[k], v[k + 1]]);
          return pts;
        }"""
    )
    check(
        "views_011 zoh geometry emits the hold-step vertex",
        zoh_pts[:1] == [[0, 0]] and [10, 0] in zoh_pts and [10, 5] in zoh_pts,
        zoh_pts,
    )

    # ── context budget: 18 live plots exceed the browser's context cap; the
    #    LRU release + on-demand re-creation must leave every widget able to
    #    draw (no permanently blank plot) ──
    eviction = page.evaluate(
        """() => new Promise((resolve) => {
          const p = 'task1msRuns';
          const made = [];
          for (let i = 0; i < 18; i++) {
            const w = __cockpit.addWidget({ type: 'plot', signals: [] });
            w.addSignal(p);
            made.push(w);
          }
          // Interact with each (a refresh — scrub/hover would do the same
          // on the bench) and verify it drew during THIS interaction.
          setTimeout(() => {
            let allDrew = true;
            for (const w of made) {
              // refresh() replaces an evicted renderer wholesale, so judge
              // the CURRENT instance: alive and drawn since (re-)creation.
              w.refresh();
              if (!(w.gl && w.gl.alive() && w.gl.drawCount > 0)) allDrew = false;
            }
            const ids = made.map(w => w.cfg.id);
            for (const id of ids) {
              __cockpit.forEachWidget(w => { if (w.cfg.id === id) w.cfg.signals.slice().forEach(s => w.removeSignal(s)); });
            }
            resolve({ allDrew, n: made.length });
          }, 300);
        })"""
    )
    check(
        "glrender 18 plots: LRU context budget leaves no permanent blank",
        eviction["allDrew"] and eviction["n"] == 18,
        eviction,
    )
    # drop the 18 scratch widgets so the tail checks see a stable canvas
    page.evaluate(
        """() => { const gone = [];
          __cockpit.forEachWidget(w => { if (!w.cfg.signals.length) gone.push(w.cfg.id); });
          for (const id of gone) { let t = null;
            __cockpit.forEachWidget(w => { if (w.cfg.id === id) t = w; });
            if (t) t.hooks.onRemove(id); } }"""
    )

    # ═══ batch 9: widget titles (app~views_016) ═══════════════════════════

    # ── [test->app~views_016~1] unset titles derive per the widget-state
    #    table; removing the earliest-added signal moves the title ──
    page.evaluate("() => __cockpit.addWatch('task1msRuns', 200)")
    page.evaluate("() => __cockpit.addWatch('serverRuns', 200)")
    titles = page.evaluate(
        """() => {
          const read = (w) => w.el.querySelector('.widget-title').textContent;
          const p = __cockpit.addWidget({ type: 'plot', signals: [] });
          const t = __cockpit.addWidget({ type: 'table', signals: [] });
          const out = { empty: read(p), table: read(t) };
          p.addSignal('task1msRuns');
          p.addSignal('serverRuns');
          out.withSignals = read(p);
          p.removeSignal('task1msRuns');       // the earliest-added leaves
          out.afterRemove = read(p);
          window.__titleWid = p.cfg.id;
          t.hooks.onRemove(t.cfg.id);          // scratch table leaves
          return out;
        }"""
    )
    check(
        "views_016 unset titles derive per the widget-state table",
        titles["empty"] == "Plot"
        and titles["table"] == "Live values"
        and titles["withSignals"] == "task1msRuns",
        titles,
    )
    check(
        "views_016 removing the earliest-added signal moves the title",
        titles["afterRemove"] == "serverRuns",
        titles,
    )

    # ── [test->app~views_016~1] a committed name replaces the unset title
    #    and survives restart ──
    twid = page.evaluate("() => window.__titleWid")
    title_span = page.locator(f"[data-widget-id='{twid}'] .widget-title")
    title_span.evaluate("el => el.scrollIntoView({ block: 'center' })")
    title_span.click()
    page.locator(f"[data-widget-id='{twid}'] .widget-title-edit").fill("Motor speeds")
    page.keyboard.press("Enter")
    named = title_span.inner_text()
    check("views_016 a committed name replaces the unset title", named == "Motor speeds", named)
    page.wait_for_timeout(700)  # let the persist debounce settle
    boot(page)
    page.wait_for_selector(f"[data-widget-id='{twid}'] .widget-title")
    restored = page.locator(f"[data-widget-id='{twid}'] .widget-title").inner_text()
    check("views_016 a set title survives restart", restored == "Motor speeds", restored)

    # ── [test->app~views_016~1] a committed empty name returns the unset title ──
    title_span = page.locator(f"[data-widget-id='{twid}'] .widget-title")
    title_span.evaluate("el => el.scrollIntoView({ block: 'center' })")
    title_span.click()
    page.locator(f"[data-widget-id='{twid}'] .widget-title-edit").fill("")
    page.keyboard.press("Enter")
    unset = title_span.inner_text()
    check(
        "views_016 a committed empty name returns the unset title",
        unset == "serverRuns",
        unset,
    )

    # ── [test->app~views_016~1] the header still drags the widget after an
    #    edit session (the title's drag exclusion must not eat the head) ──
    head_loc = page.locator(f"[data-widget-id='{twid}'] .widget-head")
    head_loc.evaluate("el => el.scrollIntoView({ block: 'center' })")
    geo0 = widget_eval(page, twid, "(w) => ({ x: w.cfg.x, y: w.cfg.y })")
    head = head_loc.bounding_box()
    page.mouse.move(head["x"] + head["width"] * 0.75, head["y"] + 8)
    page.mouse.down()
    page.mouse.move(head["x"] + head["width"] * 0.75 + 107, head["y"] + 8 + 63, steps=5)
    page.mouse.up()
    geo1 = widget_eval(page, twid, "(w) => ({ x: w.cfg.x, y: w.cfg.y })")
    check(
        "views_016 header drag still moves the widget after an edit",
        geo1 == {"x": geo0["x"] + 100, "y": geo0["y"] + 50},
        (geo0, geo1),
    )

    # ═══ batch 10: comparison cursor (views_017 anchor + views_018 deltas) ═══

    for p in (VEL_M, VEL_S, ENUM_S, U32_S):
        page.evaluate(f"() => __cockpit.addWatch({p!r}, 20)")
        wait_for_samples(page, p)
    # The gap-gate check needs a mock gap window (every 5 s of ticks) inside
    # the paused view: stream past one before pausing (~5 s of wall time).
    page.wait_for_function(
        f"() => (__cockpit.histories.get({VEL_S!r})?.ticks.length || 0) >= 5200",
        timeout=15000,
    )
    cwid = add_plot_with(page, [VEL_M, VEL_S, ENUM_S, U32_S], 20)
    widget_eval(page, cwid, f"(w) => w.setSide({U32_S!r}, 'R')")  # u32 → right axis
    page.evaluate("() => __cockpit.timeline.pause()")

    def cwidget_eval(expr, arg=None):
        """widget_eval against the comparison widget."""
        return widget_eval(page, cwid, expr, arg)

    def probe_targets(path):
        return probe_targets_on(page, cwid, path, PROBE_FRACS)

    def find_target(path):
        return find_target_on(page, cwid, path)

    def require_target(path, label):
        return require_target_on(page, cwid, path, label)

    # The anchor gesture's modifier is platform-mapped (views_017's table:
    # Ctrl; Command on macOS) — the suite must send whichever key the app
    # expects on THIS host (the darwin CI leg runs Chromium on macOS, where
    # the app listens for Meta). Zoom hotkeys stay literal Ctrl everywhere.
    ANCHOR_MOD = page.evaluate("() => __cockpit.platform.ANCHOR_KEY")

    # [test->app~views_017~1] the spec's platform-modifier table, pinned
    # both ways regardless of the host the suite runs on.
    mod_map = page.evaluate(
        "() => [__cockpit.platform.anchorModifierKeyFor('macOS'),"
        " __cockpit.platform.anchorModifierKeyFor('MacIntel'),"
        " __cockpit.platform.anchorModifierKeyFor('Windows'),"
        " __cockpit.platform.anchorModifierKeyFor('Win32'),"
        " __cockpit.platform.anchorModifierKeyFor('')]"
    )
    check(
        "views_017 anchor modifier maps Mac families to Meta, others to Control",
        mod_map[0] == "Meta" and mod_map[1] == "Meta"
        and mod_map[2] == "Control" and mod_map[3] == "Control"
        and mod_map[4] == "Control" and ANCHOR_MOD in ("Meta", "Control"),
        (mod_map, ANCHOR_MOD),
    )

    # Context-menu suppression is scoped to plot canvases (macOS synthesizes
    # a secondary click from Ctrl+click; no menu may eat a plot gesture) —
    # the rest of the app keeps the default menu.
    cm = page.evaluate(
        """() => {
          const fire = (el) => {
            const ev = new MouseEvent('contextmenu', { bubbles: true, cancelable: true });
            el.dispatchEvent(ev);
            return ev.defaultPrevented;
          };
          return { canvas: fire(document.querySelector('.plot-canvas')),
                   elsewhere: fire(document.body) };
        }"""
    )
    check(
        "context menu suppressed over plot canvases only",
        cm["canvas"] and not cm["elsewhere"],
        cm,
    )

    def ctrl_click(at):
        page.keyboard.down(ANCHOR_MOD)
        page.mouse.click(*at)
        page.keyboard.up(ANCHOR_MOD)

    anchor_state = (
        """(w) => w.anchor && {
          path: w.anchor.path, tick: w.anchor.tick, value: w.anchor.value,
          isSample: __cockpit.histories.get(w.anchor.path)?.valueAt(w.anchor.tick) === w.anchor.value,
          lx: !w.el.querySelector('.anchor-line-x').hidden,
          ly: !w.el.querySelector('.anchor-line-y').hidden,
        }"""
    )

    # ── [test->app~views_017~1] Ctrl+click drops the anchor at the pointed
    #    signal's nearest sample; both lines appear ──
    tgt_a = require_target(VEL_M, "views_017 probe found a pointable spot on the anchor signal")
    ctrl_click(tgt_a["at"])
    a0 = cwidget_eval(anchor_state)
    check(
        "views_017 ctrl+click anchors the pointed signal's nearest sample, lines shown",
        bool(a0)
        and a0["path"] == VEL_M
        and a0["isSample"]
        and abs(a0["tick"] - tgt_a["clickTick"]) <= 2
        and a0["lx"]
        and a0["ly"],
        a0,
    )

    # ── [test->app~views_017~1] a second ctrl+click replaces the anchor ──
    a0_tick = a0["tick"] if a0 else 0
    tgt_b = next(
        (c for c in probe_targets(VEL_M) if abs(c["clickTick"] - a0_tick) >= 500), None
    )
    check("views_017 probe found a second distinct spot", tgt_b is not None, tgt_b)
    if tgt_b is None:
        tgt_b = tgt_a  # same-spot fallback: dependent checks fail honestly
    ctrl_click(tgt_b["at"])
    a1 = cwidget_eval(anchor_state)
    check(
        "views_017 a second ctrl+click replaces the anchor in place",
        bool(a1) and a1["isSample"] and a1["tick"] != a0["tick"],
        (a0 and a0["tick"], a1 and a1["tick"]),
    )

    # ── [test->app~views_017~1] a sub-6 px click within 8 px of the vertical
    #    line releases the anchor ──
    line_click = cwidget_eval(
        """(w) => {
          const rect = w.el.querySelector('.plot-canvas').getBoundingClientRect();
          const [t0, t1] = w.window;
          const ax = rect.left + ((w.anchor.tick - t0) / (t1 - t0)) * rect.width;
          return [ax + 2, rect.top + rect.height - 12];
        }"""
    )
    page.mouse.click(*line_click)
    check(
        "views_017 a click on the line releases the anchor (both lines hide)",
        cwidget_eval(
            "(w) => w.anchor === null"
            " && w.el.querySelector('.anchor-line-x').hidden"
            " && w.el.querySelector('.anchor-line-y').hidden"
        ),
    )

    # ── [test->app~views_017~1] removing the anchor's signal releases ──
    ctrl_click(tgt_a["at"])
    check("views_017 re-drop for the removal check", cwidget_eval("(w) => !!w.anchor"))
    released = cwidget_eval(
        f"""(w) => {{
          w.removeSignal({VEL_M!r});
          const gone = w.anchor === null;
          w.addSignal({VEL_M!r});   // restore for the delta checks
          return gone;
        }}"""
    )
    check("views_017 the anchor's signal leaving the widget releases it", released)

    # ── [test->app~views_017~1] resume releases ──
    tgt_a = require_target(VEL_M, "views_017 probe (post re-add)")
    ctrl_click(tgt_a["at"])
    check("views_017 re-drop for the resume check", cwidget_eval("(w) => !!w.anchor"))
    page.evaluate("() => __cockpit.timeline.resume()")
    check("views_017 resume releases the anchor", cwidget_eval("(w) => w.anchor === null"))

    # ── [test->app~views_017~1] independence: a second widget anchors its
    #    own sample; each widget's lines mark itself alone ──
    page.evaluate("() => __cockpit.timeline.pause()")
    tgt_a = require_target(VEL_M, "views_017 probe (fresh pause)")
    ctrl_click(tgt_a["at"])
    check(
        "views_017 re-drop for the delta checks",
        cwidget_eval("(w) => w.anchor?.path") == VEL_M,
        cwidget_eval("(w) => w.anchor?.path"),
    )
    # The batch makes its OWN second plot — no lean on batch 9's title widget.
    twid2 = add_plot_with(page, [U32_S], 20)
    other = require_target_on(page, twid2, U32_S, "views_017 second-widget probe")
    ctrl_click(other["at"])
    indep = page.evaluate(
        f"""([cwid, twid]) => {{
          const out = {{}};
          __cockpit.forEachWidget(w => {{
            if (w.cfg.id === cwid) out.a = {{ path: w.anchor?.path, lx: !w.el.querySelector('.anchor-line-x').hidden }};
            if (w.cfg.id === twid) out.b = {{ path: w.anchor?.path, lx: !w.el.querySelector('.anchor-line-x').hidden }};
          }});
          return out;
        }}""",
        [cwid, twid2],
    )
    check(
        "views_017 two widgets hold independent anchors, lines on their own plots",
        indep["a"]["path"] == VEL_M
        and indep["b"]["path"] == U32_S
        and indep["a"]["lx"]
        and indep["b"]["lx"],
        indep,
    )
    widget_eval(page, twid2, "(w) => w.releaseAnchor()")

    # ── [test->app~views_018~1] the time delta shows on the anchoring widget
    #    with the cursor set from ANOTHER plot ──
    hover_b = page.evaluate(
        f"""(twid) => {{
          let wB = null;
          __cockpit.forEachWidget(w => {{ if (w.cfg.id === twid) wB = w; }});
          const r = wB.el.querySelector('.plot-canvas').getBoundingClientRect();
          return [r.left + r.width / 2, r.top + 10];
        }}""",
        twid2,
    )
    page.mouse.move(*hover_b)
    page.wait_for_function("() => __cockpit.cursor.tick !== null")
    dt_read = cwidget_eval(
        """(w) => {
          const el = w.el.querySelector('[data-delta-t]');
          return el && { text: el.textContent, expect: __cockpit.cursor.tick - w.anchor.tick };
        }"""
    )
    dt_num = None
    if dt_read:
        # Ticks sit on the wire's 0.05 ms grid, so the delta carries decimals.
        digits = "".join(ch for ch in dt_read["text"] if ch.isdigit() or ch == ".")
        dt_num = float(digits) * (-1 if "-" in dt_read["text"] else 1)
    check(
        "views_018 time delta shows on the anchoring widget from a foreign cursor",
        dt_read is not None and abs(dt_num - dt_read["expect"]) < 1e-6,
        dt_read,
    )

    # ── [test->app~views_018~1] value delta on a same-axis numeric pointed
    #    trace, with the anchor's arithmetic ──
    tgt_s = require_target(VEL_S, "views_018 probe found a spot on the same-axis signal")
    page.mouse.move(*tgt_s["at"])
    page.wait_for_function(
        f"""() => {{ let p = null; __cockpit.forEachWidget(w => {{ if (w.cfg.id === {cwid!r}) p = w.pointed; }});
          return p === {VEL_S!r}; }}""",
        timeout=3000,
    )
    dv_read = cwidget_eval(
        """(w, p) => {
          const el = w.el.querySelector(`[data-path="${p}"] [data-delta-v]`);
          // Expectation from the history itself, independent of the widget's
          // own cursor-value plumbing (the surface under test).
          // The cursor holds a free time, off the staggered sample grid: read
          // the signal at it the way the app does, within one period.
          const v = __cockpit.histories.get(p).valueNear(__cockpit.cursor.tick);
          return { text: el ? el.textContent : null,
                   expect: v === null || !w.anchor ? null : v - w.anchor.value };
        }""",
        VEL_S,
    )
    dv_ok = False
    if dv_read and dv_read["text"] and dv_read["expect"] is not None:
        num = float(dv_read["text"].replace("Δ", "").replace("+", "").replace(" ", ""))
        dv_ok = abs(num - dv_read["expect"]) < 2e-4
    check("views_018 same-axis pointed row carries the value delta", dv_ok, dv_read)

    # ── [test->app~views_018~1] no value delta: other axis, enum, or a
    #    cursor time with no sample ──
    gates = cwidget_eval(
        f"""async (w, [U32, ENUM, VELS]) => {{
          const has = (p) => !!w.el.querySelector(`[data-path="${{p}}"] [data-delta-v]`);
          w.applyPointed(U32);
          const otherAxis = has(U32);
          w.applyPointed(ENUM);
          const enumRow = has(ENUM);
          // A tick inside the mock's 5 s gap window (t % 5000 in
          // [4880, 5000)), within the paused view.
          const h = __cockpit.histories.get(VELS);
          const newest = h.ticks[h.ticks.length - 1];
          const gt = Math.floor(newest / 5000) * 5000 - 60;
          if (gt < w.window[0]) return {{ gapUnreachable: true }};
          w.applyPointed(VELS);
          __cockpit.setCursorTick(gt);
          """ + SETTLE_CURSOR_JS + f"""
          const row = w.el.querySelector(`[data-path="${{VELS}}"]`);
          return {{ otherAxis, enumRow,
                    gapAbsent: row ? row.textContent.includes('no sample') : null,
                    gapDelta: has(VELS) }};
        }}""",
        [U32_S, ENUM_S, VEL_S],
    )
    check(
        "views_018 no value delta off-axis, for an enum, or in a gap",
        gates
        and not gates["otherAxis"]
        and not gates["enumRow"]
        and gates["gapAbsent"] is True
        and not gates["gapDelta"],
        gates,
    )

    # ── views_017/views_009 seam: a ctrl+drag neither zooms nor drops; a
    #    plain drag-select still zooms and the anchor survives it ──
    win0 = page.evaluate("() => __cockpit.timeline.currentWindow()")
    tick_before = cwidget_eval("(w) => w.anchor && w.anchor.tick")
    box = cwidget_eval(
        "(w) => { const r = w.el.querySelector('.plot-canvas').getBoundingClientRect();"
        " return { x: r.left, y: r.top, w: r.width, h: r.height }; }"
    )
    page.keyboard.down(ANCHOR_MOD)
    page.mouse.move(box["x"] + box["w"] * 0.3, box["y"] + box["h"] - 20)
    page.mouse.down()
    page.mouse.move(box["x"] + box["w"] * 0.6, box["y"] + box["h"] - 20, steps=4)
    page.mouse.up()
    page.keyboard.up(ANCHOR_MOD)
    win1 = page.evaluate("() => __cockpit.timeline.currentWindow()")
    tick_mid = cwidget_eval("(w) => w.anchor && w.anchor.tick")
    check(
        "views_017 ctrl+drag neither zooms nor re-drops",
        win1 == win0 and tick_mid == tick_before,
        (win0, win1, tick_before, tick_mid),
    )
    page.mouse.move(box["x"] + box["w"] * 0.2, box["y"] + box["h"] - 20)
    page.mouse.down()
    page.mouse.move(box["x"] + box["w"] * 0.7, box["y"] + box["h"] - 20, steps=4)
    page.mouse.up()
    win2 = page.evaluate("() => __cockpit.timeline.currentWindow()")
    tick_after = cwidget_eval("(w) => w.anchor && w.anchor.tick")
    check(
        "views_009 drag-select still zooms with an anchor held, anchor survives",
        win2 != win1 and tick_after == tick_before,
        (win1, win2, tick_before, tick_after),
    )

    # ── [test->app~views_017~1] hidden lines are not release targets: a line
    #    whose coordinate left the window/range must not keep a phantom 8 px
    #    click strip at its projected position ──
    page.evaluate("() => __cockpit.timeline.resume()")
    page.evaluate("() => __cockpit.timeline.pause()")
    tgt_h = require_target(VEL_M, "views_017 probe (hidden-line block)")
    ctrl_click(tgt_h["at"])
    check(
        "views_017 drop for the hidden-line block",
        cwidget_eval("(w) => w.anchor?.path") == VEL_M,
    )

    # (a) a manual scale projects the horizontal line 4 px above the canvas
    #     top (hidden); the vertical stays visible.
    seta = cwidget_eval(
        """(w) => {
          const rect = w.el.querySelector('.plot-canvas').getBoundingClientRect();
          const h = rect.height, v = w.anchor.value, D = 10;
          const min = v - D * (1 + 4 / h);   // ay lands at exactly -4 px
          w.setManualRange(w.sideOf(w.anchor.path), min, min + D);
          const [t0, t1] = w.window;
          return {
            rect: { x: rect.left, y: rect.top, w: rect.width, h },
            ax: ((w.anchor.tick - t0) / (t1 - t0)) * rect.width,
            ay: (1 - (v - min) / D) * h,
            lxHidden: w.el.querySelector('.anchor-line-x').hidden,
            lyHidden: w.el.querySelector('.anchor-line-y').hidden,
          };
        }"""
    )
    check(
        "views_017 manual scale hides only the horizontal line",
        seta and not seta["lxHidden"] and seta["lyHidden"] and -8 <= seta["ay"] <= 0,
        seta,
    )
    ra = seta["rect"]
    px_off = ra["x"] + (seta["ax"] + 150 if seta["ax"] + 158 < ra["w"] else seta["ax"] - 150)
    page.mouse.click(px_off, ra["y"] + 3)  # 7 px from the hidden line's projection
    check(
        "views_017 a hidden horizontal line is not a release target",
        cwidget_eval("(w) => !!w.anchor"),
    )
    page.mouse.click(ra["x"] + seta["ax"] + 2, ra["y"] + ra["h"] - 12)
    check(
        "views_017 the still-visible vertical line releases (horizontal hidden)",
        cwidget_eval("(w) => w.anchor === null"),
    )
    cwidget_eval("(w) => w.setScaleMode('L', 'auto')")

    # (b) a paused zoom past the anchor time projects the vertical line 5 px
    #     left of the canvas (hidden); a manual range keeps the horizontal
    #     mid-canvas and visible.
    tgt_h = require_target(VEL_M, "views_017 probe (zoom-hide block)")
    ctrl_click(tgt_h["at"])
    setb = cwidget_eval(
        """async (w) => {
          const rect = w.el.querySelector('.plot-canvas').getBoundingClientRect();
          const v = w.anchor.value;
          w.setManualRange(w.sideOf(w.anchor.path), v - 5, v + 5); // ay = h/2, visible
          const [t0, t1] = w.window;
          const S = (t1 - t0) * 0.3;
          __cockpit.timeline.selectRange(w.anchor.tick + (5 * S) / rect.width,
                                         w.anchor.tick + (5 * S) / rect.width + S);
          await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
          const [u0, u1] = w.window;
          return {
            rect: { x: rect.left, y: rect.top, w: rect.width, h: rect.height },
            ax: ((w.anchor.tick - u0) / (u1 - u0)) * rect.width,
            ay: w.yPxOf(v, w.sideOf(w.anchor.path), rect.height),
            lxHidden: w.el.querySelector('.anchor-line-x').hidden,
            lyHidden: w.el.querySelector('.anchor-line-y').hidden,
          };
        }"""
    )
    check(
        "views_017 zoom past the anchor hides only the vertical line",
        setb and setb["lxHidden"] and not setb["lyHidden"] and -8 <= setb["ax"] <= 0,
        setb,
    )
    rb = setb["rect"]
    page.mouse.click(rb["x"] + 2, rb["y"] + rb["h"] - 12)  # 7 px from hidden lx
    check(
        "views_017 a hidden vertical line is not a release target",
        cwidget_eval("(w) => !!w.anchor"),
    )
    page.mouse.click(rb["x"] + rb["w"] * 0.75, rb["y"] + setb["ay"] + 2)
    check(
        "views_017 the still-visible horizontal line releases (vertical hidden)",
        cwidget_eval("(w) => w.anchor === null"),
    )

    # (c) both lines hidden: bare clicks release nothing anywhere; Resume
    #     still releases.
    page.evaluate("() => __cockpit.timeline.resume()")
    page.evaluate("() => __cockpit.timeline.pause()")
    cwidget_eval("(w) => w.setScaleMode('L', 'auto')")
    tgt_h = require_target(VEL_M, "views_017 probe (both-hidden block)")
    ctrl_click(tgt_h["at"])
    setc = cwidget_eval(
        """async (w) => {
          const rect = w.el.querySelector('.plot-canvas').getBoundingClientRect();
          const h = rect.height, v = w.anchor.value, D = 10;
          w.setManualRange(w.sideOf(w.anchor.path), v - D * (1 + 4 / h) , v - D * (1 + 4 / h) + D);
          const [t0, t1] = w.window;
          const S = (t1 - t0) * 0.3;
          __cockpit.timeline.selectRange(w.anchor.tick + (5 * S) / rect.width,
                                         w.anchor.tick + (5 * S) / rect.width + S);
          // A refresh already in flight from the click defers this one to
          // the next frame: settle before reading the lines.
          await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
          return {
            rect: { x: rect.left, y: rect.top, w: rect.width, h: rect.height },
            lxHidden: w.el.querySelector('.anchor-line-x').hidden,
            lyHidden: w.el.querySelector('.anchor-line-y').hidden,
          };
        }"""
    )
    check(
        "views_017 both lines hidden (zoom + manual scale)",
        setc and setc["lxHidden"] and setc["lyHidden"],
        setc,
    )
    rc = setc["rect"]
    for cx, cy in [
        (rc["x"] + 2, rc["y"] + rc["h"] / 2),
        (rc["x"] + rc["w"] - 3, rc["y"] + rc["h"] / 2),
        (rc["x"] + rc["w"] / 2, rc["y"] + 3),
        (rc["x"] + rc["w"] / 2, rc["y"] + rc["h"] - 3),
        (rc["x"] + rc["w"] / 2, rc["y"] + rc["h"] / 2),
    ]:
        page.mouse.click(cx, cy)
    check(
        "views_017 with both lines hidden no bare click releases",
        cwidget_eval("(w) => !!w.anchor"),
    )
    page.evaluate("() => __cockpit.timeline.resume()")
    check(
        "views_017 resume releases a fully-hidden anchor",
        cwidget_eval("(w) => w.anchor === null"),
    )

    # ── [test->app~views_017~1] ctrl+re-drop within 8 px of an anchor line
    #    replaces (the set action wins over the release gesture) ──
    page.evaluate("() => __cockpit.timeline.pause()")
    cwidget_eval("(w) => w.setScaleMode('L', 'auto')")
    tgt_h = require_target(VEL_M, "views_017 probe (precedence block)")
    ctrl_click(tgt_h["at"])
    old_tick = cwidget_eval("(w) => w.anchor && w.anchor.tick")
    near_line = cwidget_eval(
        """(w, path) => {
          const canvas = w.el.querySelector('.plot-canvas');
          const rect = canvas.getBoundingClientRect();
          const [t0, t1] = w.window;
          const ax = ((w.anchor.tick - t0) / (t1 - t0)) * rect.width;
          // A spot ON the anchor's own trace, 4-8 px right of the vertical
          // line — inside the release strip, but Ctrl must re-drop instead.
          """ + NEAREST_Y_JS + """
          for (const dx of [4, 6, 8]) {
            const px = ax + dx;
            if (px > rect.width - 3) continue;
            const t = w.tickAtPx(px, rect.width);
            const y = nearestY(w, path, t, rect);
            if (y === null) continue;
            const py = Math.min(rect.height - 3, Math.max(3, y + 3));
            const at = [rect.left + px, rect.top + py];
            if (document.elementFromPoint(...at)?.closest('.plot-canvas') !== canvas) continue;
            if (w.computePointed(at[0], at[1], canvas) !== path) continue;
            return at;
          }
          return null;
        }""",
        VEL_M,
    )
    check("views_017 probe found an on-trace spot inside the release strip", near_line is not None, near_line)
    ctrl_click(near_line)
    redropped = cwidget_eval("(w) => w.anchor && w.anchor.tick")
    check(
        "views_017 ctrl+click inside the release strip re-drops, not releases",
        redropped is not None and redropped != old_tick,
        (old_tick, redropped),
    )
    page.evaluate("() => __cockpit.timeline.resume()")
    page.mouse.move(10, 10)

    # ── history ring: a single oversized append() stays consistent — the
    #    ring force-drops its oldest chunk instead of writing past capacity
    #    (regression for the silent-overflow QA finding; only the test/seed
    #    surface can produce an append this large) ──
    ring = page.evaluate(
        """() => {
          const proto = [...__cockpit.histories.values()][0].constructor;
          const h = new proto(200); // slowest period -> smallest capacity
          const cap = h._cap;
          const pts = [];
          let t = 0;
          for (let i = 0; i < cap + 5; i++) { t += 10; pts.push([t, i]); }
          h.append(pts);
          const [xs, ys] = h.windowTable(t - 50, t);
          let ascending = true;
          for (let i = 1; i < xs.length; i++) if (!(xs[i] > xs[i - 1])) ascending = false;
          return {
            cap, len: h.size, newest: h.newestTick(), expected: t,
            tail_ok: ascending && xs.length === 6 && ys.every(v => Number.isFinite(v)),
            at_newest: h.valueAt(t),
          };
        }"""
    )
    check(
        "history ring survives an oversized single append",
        ring["len"] <= ring["cap"]
        and ring["newest"] == ring["expected"]
        and ring["tail_ok"]
        and ring["at_newest"] == ring["cap"] + 4,
        ring,
    )

    # ── history ring: the wire's u32 cycle index wraps after ~59.65 h and the
    #    tick domain restarts near zero — the ring must start the new domain
    #    instead of rejecting every tick as stale forever ──
    wrapped = page.evaluate(
        """() => {
          const proto = [...__cockpit.histories.values()][0].constructor;
          const h = new proto(200);
          h.append([[200_000_000, 1], [200_000_010, 2]]);
          h.append([[0, 3], [10, 4]]);   // the index wrapped
          return { len: h.size, oldest: h.tickAtIndex(0), newest: h.newestTick(),
                   at0: h.valueAt(0), gaps: h.gaps.length };
        }"""
    )
    check(
        "history restarts its tick domain on a cycle-index wrap",
        wrapped["len"] == 2
        and wrapped["oldest"] == 0
        and wrapped["newest"] == 10
        and wrapped["at0"] == 3
        and wrapped["gaps"] == 0,
        wrapped,
    )

    # ── [test->app~views_001~1] a gap span's endpoints are real samples, so
    #    the sample that ends one gap and starts the next survives with its
    #    own break: alternating loss is one span per missing record, not one
    #    span swallowing the lot ──
    merged = page.evaluate(
        """async () => {
          const { envelopeTable } = await import('./js/workspace/decimate.js');
          const proto = [...__cockpit.histories.values()][0].constructor;
          const h = new proto(20);                  // 1 ms period
          // Every other record lost: ticks 0,2,…,14 over seven real gaps.
          h.append([0, 2, 4, 6, 8, 10, 12, 14].map((t, i) => [t, i]));
          const [xs, ys] = h.windowTable(0, 14);
          const [exs, eys] = envelopeTable(h, 0, 14, 1000);
          let ascending = true;
          for (let i = 1; i < exs.length; i++) if (!(exs[i] > exs[i - 1])) ascending = false;
          return {
            gaps: h.gaps.length, first: h.gaps[0], last: h.gaps[h.gaps.length - 1],
            breaks: ys.filter((v) => v === null).length,
            ebreaks: eys.filter((v) => v === null).length,
            samples: eys.filter((v) => v !== null).length,
            same: JSON.stringify([xs, ys]) === JSON.stringify([exs, eys]), ascending,
          };
        }"""
    )
    check(
        "views_001 every dropped record is its own gap span and its own break",
        merged["gaps"] == 7
        and merged["first"] == [0, 2]
        and merged["last"] == [12, 14]
        and merged["breaks"] == 7
        and merged["ebreaks"] == 7
        and merged["samples"] == 8
        and merged["same"]
        and merged["ascending"],
        merged,
    )

    # ── [test->app~views_001~1] past the span bound the oldest gaps coalesce
    #    pairwise: the coalesced span is ONE break and the samples inside it
    #    are not rendered — and a coalesced NULL run still renders the finite
    #    samples it spans, nulls only where a null was stored ──
    coalesced = page.evaluate(
        """async () => {
          const { envelopeTable } = await import('./js/workspace/decimate.js');
          const proto = [...__cockpit.histories.values()][0].constructor;
          const h = new proto(20);                  // 1 ms period
          h.append([[0, 0], [1, 1], [10, 2], [11, 3], [20, 4], [21, 5]]);
          h.gaps.length = 0;
          h.gaps.push([1, 20]);                     // as the cap coalesces them
          const [xs, ys] = h.windowTable(0, 21);
          const [exs, eys] = envelopeTable(h, 0, 21, 1000);
          const g = new proto(20);
          g.append([[0, null], [1, 1], [2, 2], [3, null], [4, 4]]);
          g._nullRuns.length = 0;
          g._nullRuns.push([0, 3]);                 // one coalesced null run
          const [nxs, nys] = envelopeTable(g, 0, 4, 1000);
          return {
            inside: exs.filter((x) => x > 1 && x < 20 && eys[exs.indexOf(x)] !== null),
            breaks: eys.filter((v) => v === null).length,
            same: JSON.stringify([xs, ys]) === JSON.stringify([exs, eys]),
            nulls: nys.filter((v) => v === null).length,
            finite: nys.filter((v) => v !== null).length,
            nxs,
          };
        }"""
    )
    check(
        "views_001 a coalesced span is one break and renders none of its samples",
        coalesced["inside"] == []
        and coalesced["breaks"] == 1
        and coalesced["same"]
        and coalesced["nulls"] == 2
        and coalesced["finite"] == 3,
        coalesced,
    )

    # ── [test->app~views_001~1] history gap bookkeeping stays BOUNDED and
    #    sub-linear: a lossy link pushes a gap per dropped record, and an
    #    unbounded list makes every frame O(gaps) — slow frames cost more
    #    records, which is the spiral that stalled the app in the field. Past
    #    the bound the oldest coalesce, but a window's spans stay within a
    #    factor of its real discontinuities and the newest keep full
    #    resolution — one rendered break each ──
    burst = page.evaluate(
        """async () => {
          const { envelopeTable } = await import('./js/workspace/decimate.js');
          const proto = [...__cockpit.histories.values()][0].constructor;
          const h = new proto(1);                   // one-cycle, 0.05 ms period
          const pts = [];
          let t = 0;
          // 100 000 discontinuities: three samples, one dropped, repeated.
          for (let i = 0; i < 400_000; i++) {
            t += 0.05;
            if (i % 4 === 3) continue;
            pts.push([t, i % 11]);
          }
          h.append(pts);
          const newest = h.newestTick();
          let worst_ms = 0, in_window = 0;
          for (let k = 0; k < 20; k++) {
            const a = newest - 1000 - k;
            const t0 = performance.now();
            const [xs] = h.windowTable(a, a + 1000);
            in_window = h.gapsIn(a, a + 1000).length;
            worst_ms = Math.max(worst_ms, performance.now() - t0);
            if (!xs.length) return { error: "empty window" };
          }
          // The rendered window: the renderer and every hit-test bisect these
          // xs, so a span covering samples must not unsort them.
          const [exs] = envelopeTable(h, newest - 1000, newest, 800);
          let ascending = true;
          for (let i = 1; i < exs.length; i++) if (!(exs[i] > exs[i - 1])) ascending = false;
          // A window narrow enough to give every gap its own pixel column:
          // each still renders as its own break.
          const [, nys] = envelopeTable(h, newest - 2, newest, 800);
          return {
            gaps: h.gaps.length, samples: h.size, worst_ms, in_window, ascending,
            discontinuities: 5000,                  // 1000 ms at one per 0.2 ms
            newest_gaps: h.gapsIn(newest - 2, newest).length,
            newest_breaks: nys.filter((v) => v === null).length,
          };
        }"""
    )
    # The wall-clock term is the render budget's business, not this check's:
    # a loaded CI runner measures the same code many times slower.
    worst_limit = 5.0 if BUDGET_FULL else 25.0
    check(
        "views_001 history bounds its gap list and renders a window fast under 100k drops",
        burst.get("gaps", 1e9) <= 4096
        and burst.get("in_window", 0) * 2 >= burst.get("discontinuities", 0)
        and burst.get("in_window", 0) <= burst.get("discontinuities", 0)
        and burst.get("ascending", False)
        and burst.get("newest_gaps", 0) >= 5
        and burst.get("newest_breaks", 0) >= burst.get("newest_gaps", 0)
        and burst.get("worst_ms", 1e9) < worst_limit,
        burst,
    )

    # ═══ batch 11: live smooth scroll — the window glides at display rate
    #     while geometry stays at batch rate (presentation cadence,
    #     unspecced; the FPS-cell precedent) ═══

    # (a) cached-geometry scroll redraws track the page's REAL frame rate
    #     (measured in-page — an absolute fps floor would just re-test the
    #     host machine's load) and land well above batch-rate draws
    page.evaluate("() => __cockpit.timeline.resume()")
    rates = page.evaluate(
        """async () => {
          let n = 0;
          __cockpit.forEachWidget((w) => {
            if (w.scrollTick && w.cfg.signals?.length && w.gl) n++;
          });
          const s0 = __cockpit.perf.snapshot();
          let rafs = 0;
          const t0 = performance.now();
          await new Promise((done) => {
            const tick = (now) => {
              rafs++;
              if (now - t0 < 2000) requestAnimationFrame(tick); else done();
            };
            requestAnimationFrame(tick);
          });
          const s1 = __cockpit.perf.snapshot();
          return { n, rafs, scrolls: s1.scrolls - s0.scrolls, draws: s1.draws - s0.draws };
        }"""
    )
    # Per plot, at least half the page's frames scrolled (the lead clamp
    # legitimately freezes the tail of a slow batch gap), and scroll
    # updates outnumber geometry draws — the feature's whole point.
    # Liveliness gate: below ~10 rAF/s the host is not rendering frames to
    # track — the cadence claim is unmeasurable there, so skip with the
    # observed numbers rather than re-test load; a merely-busy box still
    # asserts and passes.
    if rates["rafs"] >= 20:  # 2 s window
        # The beat-draws ratio only discriminates when the display ticks
        # meaningfully faster than geometry lands: at rAF ≈ batch cadence
        # scrolls cannot outnumber draws 1.5x by construction — gate that
        # clause on rafs ≥ 2x draws; the frame-tracking clause asserts at
        # any liveliness.
        beat_ok = (
            rates["scrolls"] > rates["draws"] * 1.5
            if rates["rafs"] >= rates["draws"] * 2
            else True
        )
        if rates["rafs"] < rates["draws"] * 2:
            print(f"  [note] beat-draws clause ungated only above 2x batch cadence — {rates}")
        check(
            "smooth scroll: per-plot scroll redraws track the frame rate, beat draws",
            rates["n"] > 0
            and rates["scrolls"] >= rates["n"] * rates["rafs"] * 0.5
            and beat_ok,
            rates,
        )
    else:
        print(f"  [skip] smooth-scroll cadence: host delivered {rates['rafs']} rAF in 2 s — {rates}")
    walk = page.evaluate(
        """async () => {
          const ends = [];
          const t0 = performance.now();
          let newest0 = 0;
          for (const h of __cockpit.histories.values()) {
            const t = h.newestTick(); if (t != null && t > newest0) newest0 = t;
          }
          for (let i = 0; i < 15; i++) {
            ends.push(__cockpit.timeline.displayWindow()[1]);
            await new Promise((r) => setTimeout(r, 100));
          }
          let mono = true;
          for (let i = 1; i < ends.length; i++) if (ends[i] < ends[i - 1]) mono = false;
          let newest1 = 0;
          for (const h of __cockpit.histories.values()) {
            const t = h.newestTick(); if (t != null && t > newest1) newest1 = t;
          }
          return { mono, advance: ends[ends.length - 1] - ends[0],
                   wall: performance.now() - t0, dataAdv: newest1 - newest0 };
        }"""
    )
    # The display clock may only track DELIVERED data plus the lead clamp:
    # on a starved host the devmock's own batch emitter gaps and the clamp
    # honestly freezes through them, so the advance floor is bounded by the
    # data's advance, never by wall time. Monotonicity is load-independent
    # honesty and is asserted in EVERY condition. With healthy data flow
    # (dataAdv >= 900) the display must track it (>= 75% covers clamp-freeze
    # tails); with a starved emitter the floor is unmeasurable — skip with
    # the numbers. The upper bound stays: advance never exceeds wall + lead.
    upper_ok = walk["advance"] <= walk["wall"] + 200
    if walk["dataAdv"] >= 900:
        check(
            "smooth scroll: display window end is monotonic and tracks wall time",
            walk["mono"] and walk["advance"] >= min(900, walk["dataAdv"] * 0.75) and upper_ok,
            walk,
        )
    else:
        print(f"  [skip] smooth-scroll advance floor: emitter starved (dataAdv={walk['dataAdv']}) — {walk}")
        check(
            "smooth scroll: display window end is monotonic and tracks wall time",
            walk["mono"] and upper_ok,
            walk,
        )

    # (b) honesty: the displayed now never leads the newest data past the
    #     lead clamp (a stalled stream freezes instead of scrolling on)
    lead = page.evaluate(
        """async () => {
          let worst = -1e9;
          for (let i = 0; i < 20; i++) {
            let newest = 0;
            for (const h of __cockpit.histories.values()) {
              const t = h.newestTick();
              if (t != null && t > newest) newest = t;
            }
            const d = __cockpit.timeline.displayWindow()[1] - newest;
            if (d > worst) worst = d;
            await new Promise((r) => setTimeout(r, 60));
          }
          return worst;
        }"""
    )
    check("smooth scroll: display lead stays within the clamp", lead <= 80, lead)

    # (c) cursor mapping under a scrolling window: a pointermove lands on
    #     the sample nearest the time the displayed window puts under the
    #     pointer (same-task read — the window cannot advance mid-evaluate).
    #     The expectation is derived INDEPENDENTLY from displayWindow + rect
    #     math and the histories, never from the widget's own mapping (which
    #     is the code under test).
    cur = page.evaluate(
        """() => {
          let out = null;
          __cockpit.forEachWidget((w) => {
            if (out || !w.scrollTick || !w.cfg.signals?.length) return;
            const canvas = w.el.querySelector('.plot-canvas');
            const rect = canvas.getBoundingClientRect();
            if (rect.width < 50) return;
            const px = rect.width * 0.6;
            canvas.dispatchEvent(new PointerEvent('pointermove', {
              clientX: rect.left + px, clientY: rect.top + rect.height / 2, bubbles: true,
            }));
            const [d0, d1] = __cockpit.timeline.displayWindow();
            const expected = d0 + (px / rect.width) * (d1 - d0);
            let nearest = Infinity, period = 0, onSample = false;
            const tick = __cockpit.cursor.tick;
            for (const p of w.cfg.signals) {
              const h = __cockpit.histories.get(p);
              if (!h || !h.size) continue;
              if (h.valueAt(tick) !== null) onSample = true;
              const i = h.indexAtOrAfter(expected);
              for (const j of [i - 1, i]) {
                if (j < 0 || j >= h.size || h.valueAtIndex(j) === null) continue;
                const d = Math.abs(h.tickAtIndex(j) - expected);
                if (d < nearest) { nearest = d; period = h.period; }
              }
            }
            // views_005's snap bound, derived the way the spec states it.
            const bound = Math.max(period, ((d1 - d0) / rect.width) * 4);
            out = { tick, expected, nearest, bound, onSample, err: Math.abs(tick - expected) };
          });
          return out;
        }"""
    )
    # Within the bound the cursor sits on a real sample — exactly the nearest
    # one, not merely no farther than it; past it the pointed time stands.
    snapped = cur is not None and cur["nearest"] <= cur["bound"]
    check(
        "smooth scroll: cursor tick matches the displayed window's mapping",
        cur is not None
        and (
            (abs(cur["err"] - cur["nearest"]) < 1e-6 and cur["onSample"])
            if snapped
            else cur["err"] < 1e-6
        ),
        cur,
    )
    page.mouse.move(10, 10)

    # (d) paused parks the scroll loop: the scroll counter goes flat
    page.evaluate("() => __cockpit.timeline.pause()")
    page.wait_for_timeout(400)  # drain any queued frame
    p0 = page.evaluate("() => __cockpit.perf.snapshot().scrolls")
    page.wait_for_timeout(700)
    p1 = page.evaluate("() => __cockpit.perf.snapshot().scrolls")
    check("smooth scroll: paused stops scroll redraws", p1 == p0, (p0, p1))
    page.evaluate("() => __cockpit.timeline.resume()")

    # (e) dash-phase continuity: a fixed sample's dash phase holds across
    #     geometry rebuilds while the live window clips the run's left edge
    #     (regression: the clipped run re-anchored its arc datum per batch,
    #     popping the phase 3.6-6.3 px per rebuild at a 13 px period)
    DASH_SIG = "IO_AS5048_data.channels[0].angle_deg"
    prev_span = page.evaluate("() => __cockpit.timeline.get().span_ms")
    page.evaluate(
        """(sig) => {
          __cockpit.addWatch(sig, 200);
          const w = __cockpit.addWidget({ type: 'plot', signals: [] });
          w.addSignal(sig);
          window.__dashWid = w.cfg.id;
          const a = __cockpit.appearance.of(sig) || {};
          __cockpit.appearance.set(sig, { ...a, style: 'dashed' });
          __cockpit.timeline.setSpan(5000);
        }""",
        DASH_SIG,
    )
    page.wait_for_function(
        f"() => (__cockpit.histories.get({DASH_SIG!r})?.size || 0) > 300", timeout=8000
    )
    page.wait_for_timeout(400)
    dash = page.evaluate(
        """async (sig) => {
          let w = null;
          __cockpit.forEachWidget((x) => { if (x.cfg.id === window.__dashWid) w = x; });
          if (!w || !w._built?.length || !w._built[0].runs?.length) {
            return { n: 0, worst: -1 };
          }
          const PERIOD = 8 + 5; // the dashed style's on+off, css px
          const arcAtX = (v, x) => {
            if (!v || v.length < 3 || x < v[0] - 1e-6) return null;
            for (let k = 0; k + 3 < v.length; k += 3) {
              if (v[k + 3] >= x) {
                const xA = v[k], yA = v[k + 1], aA = v[k + 2];
                const dx = v[k + 3] - xA;
                if (dx <= 1e-9) return v[k + 5];
                const t = (x - xA) / dx;
                const y = yA + t * (v[k + 4] - yA);
                return aA + Math.hypot(x - xA, y - yA);
              }
            }
            return null;
          };
          // A fixed sample INSIDE the window-clipped first run (75% along
          // it, so it outlives ~20 rebuilds of left-clip churn); the arc
          // lookup scans every run — the sample's run index drifts as
          // earlier runs scroll out.
          const v0 = w._built[0].runs[0].verts;
          const xPick = v0[0] + (v0[v0.length - 3] - v0[0]) * 0.75;
          const T = w.window[0] + xPick / w._pxPerMs;
          const phases = [];
          let last = w.gl.drawCount;
          const t0 = performance.now();
          while (phases.length < 20 && performance.now() - t0 < 4000) {
            await new Promise((r) => setTimeout(r, 30));
            if (w.gl.drawCount === last) continue;
            last = w.gl.drawCount;
            const x = (T - w.window[0]) * w._pxPerMs;
            let arc = null;
            for (const run of w._built[0]?.runs || []) {
              arc = arcAtX(run.verts, x);
              if (arc !== null) break;
            }
            if (arc !== null) phases.push(((arc % PERIOD) + PERIOD) % PERIOD);
          }
          let worst = 0;
          for (const ph of phases) {
            let d = Math.abs(ph - phases[0]);
            d = Math.min(d, PERIOD - d);
            if (d > worst) worst = d;
          }
          return { n: phases.length, worst };
        }""",
        DASH_SIG,
    )
    # The 12-rebuild floor assumes batch-rate rebuilds land within the 4 s
    # probe window; a starved host delivers fewer. The PHASE bound is the
    # regression being pinned (the bug popped 3.6+ px on EVERY rebuild, so
    # even a handful of samples catches it) and is asserted whenever any
    # rebuild was observed; only the cadence expectation relaxes, noted.
    if dash["n"] < 12:
        print(f"  [note] dash-phase probe saw only {dash['n']} rebuilds in 4 s (loaded host)")
    if dash["n"] >= 1:
        check(
            "smooth scroll: dash phase of a fixed sample holds across rebuilds",
            0 <= dash["worst"] <= 0.25,
            dash,
        )
    else:
        print("  [skip] dash-phase continuity: no rebuilds observed under load")
    page.evaluate(
        """([sig, span]) => {
          const a = __cockpit.appearance.of(sig) || {};
          __cockpit.appearance.set(sig, { ...a, style: null });
          __cockpit.timeline.setSpan(span);
        }""",
        [DASH_SIG, prev_span],
    )

    # ═══ batch 12 (bench): cable-pull reconnect + watch reinstall ═══
    # The real-hardware failure pair: a replugged port's first open fails
    # while the OS finishes device setup (killing the old poll), and the
    # board clears its watch list with the CDC line state (the committed-
    # list cache then swallowed the reinstall).

    fresh_boot(page)
    add_plot_with(page, ["task1msRuns"], period=200)
    wait_for_samples(page, "task1msRuns")
    installs0 = page.evaluate("() => (window.__devmockInstalls || []).length")

    # ── [test->app~conn_001~1] pull: lost state, port out of enumeration ──
    page.evaluate("() => window.__devmockConn.pull()")
    page.wait_for_function("() => __cockpit.store.connection.state === 'lost'")
    check(
        "conn_001 cable pull lands in the lost state with the lost pill",
        page.evaluate("() => document.querySelector('.conn-port--lost') !== null"),
        page.evaluate("() => __cockpit.store.connection.state"),
    )
    ports = page.evaluate("async () => (await __cockpit.api.listPorts()).map((p) => p.name)")
    check("conn_001 pulled port leaves enumeration", "COM8" not in ports, ports)

    # ── [test->app~conn_001~1] replug with ONE failing open: the poll must
    #    ride through the failure and reconnect without user action ──
    page.evaluate("() => window.__devmockConn.replug({ failConnects: 1 })")
    reconnected = True
    try:
        page.wait_for_function(
            "() => __cockpit.store.connection.state === 'connected'", timeout=10000
        )
    except Exception:
        reconnected = False
    check(
        "conn_001 replug auto-reconnects without user action, surviving a failed first open",
        reconnected,
        page.evaluate("() => [__cockpit.store.connection.state, __cockpit.store.connectError]"),
    )

    # ── [test->app~conn_001~1] the unchanged watch list recommits in full,
    #    exactly once, and the stream comes back to life ──
    page.wait_for_function(
        f"() => (window.__devmockInstalls || []).length > {installs0}", timeout=5000
    )
    page.wait_for_timeout(900)  # settle: room for any duplicate install to land
    installs = page.evaluate(f"() => window.__devmockInstalls.slice({installs0})")
    check(
        "conn_001 reconnect recommits the unchanged watch list exactly once",
        len(installs) == 1 and [w["path"] for w in installs[0]] == ["task1msRuns"],
        installs,
    )
    page.wait_for_function(
        "() => (__cockpit.histories.get('task1msRuns')?.size || 0) > 100", timeout=8000
    )
    h0 = page.evaluate("() => __cockpit.histories.get('task1msRuns').size")
    flowing = True
    try:
        page.wait_for_function(
            f"() => __cockpit.histories.get('task1msRuns').size > {h0}", timeout=8000
        )
    except Exception:
        flowing = False
    h1 = page.evaluate("() => __cockpit.histories.get('task1msRuns').size")
    check("conn_001 stream restarts and histories repopulate after reconnect", flowing and h1 > h0, (h0, h1))
    val = page.locator(".watch-row .watch-value").first.inner_text()
    check("conn_001 watch panel shows a live value after reconnect", val not in ("", "no sample"), val)

    # ── [test->app~conn_001~1] manual-connect variant reinstalls too (the
    #    invalidation is connection-driven, not poll-driven) ──
    installs1 = page.evaluate("() => (window.__devmockInstalls || []).length")
    page.evaluate("() => window.__devmockConn.pull()")
    page.wait_for_function("() => __cockpit.store.connection.state === 'lost'")
    page.evaluate(
        "() => { window.__devmockConn.replug(); return __cockpit.api.connect('COM8'); }"
    )
    page.wait_for_function("() => __cockpit.store.connection.state === 'connected'")
    page.wait_for_function(
        f"() => (window.__devmockInstalls || []).length > {installs1}", timeout=5000
    )
    manual = page.evaluate(f"() => window.__devmockInstalls.length - {installs1}")
    check("conn_001 manual reconnect also reinstalls the watch list", manual == 1, manual)

    # ── [test->app~obs_002~1] a connection re-reads the loaded .elf, so a
    #    file rebuilt on disk since it was chosen gates by its current identity ──
    loads0 = page.evaluate("() => window.__devmockElfLoads || 0")
    page.evaluate("() => window.__devmockConn.pull()")
    page.wait_for_function("() => __cockpit.store.connection.state === 'lost'")
    page.evaluate(
        "() => { window.__devmockConn.replug(); return __cockpit.api.connect('COM8'); }"
    )
    page.wait_for_function("() => __cockpit.store.connection.state === 'connected'")
    page.wait_for_function(f"() => (window.__devmockElfLoads || 0) > {loads0}", timeout=5000)
    gate = page.evaluate("() => __cockpit.store.gate")
    check("obs_002 connecting re-reads the loaded .elf and gates on its current identity", gate == "matched", gate)

    # ═══ batch 13 (bench round 3): anchor preview, widget launcher, watch
    # drag sources, UI zoom (the views_009 dead-stop lives with its batch) ═══

    fresh_boot(page)
    cwid = add_plot_with(page, [VEL_M, VEL_S], 20)
    for p in (VEL_M, VEL_S):
        wait_for_samples(page, p)
    page.evaluate("() => __cockpit.timeline.pause()")

    # ── [test->app~views_019~1] Ctrl held with a pointed trace shows the
    #    candidate mark at the nearest sample's value (the key-only path:
    #    the pointer parked first, Ctrl pressed with the mouse still) ──
    tgt = require_target(VEL_M, "views_019 probe found a pointable spot")
    page.mouse.move(*tgt["at"])
    page.wait_for_timeout(80)
    page.keyboard.down(ANCHOR_MOD)
    page.wait_for_timeout(80)
    p0 = cwidget_eval(
        """(w) => {
          const el = w.el.querySelector('.anchor-preview-y');
          const rect = w.el.querySelector('.plot-canvas').getBoundingClientRect();
          const pv = w.preview;
          return {
            shown: !el.hidden,
            path: pv?.path ?? null,
            tick: pv?.tick ?? null,
            isSample: pv ? __cockpit.histories.get(pv.path)?.valueAt(pv.tick) === pv.value : false,
            yErr: pv && !el.hidden
              ? Math.abs((parseFloat(el.style.top) / 100) * rect.height
                         - w.yPxOf(pv.value, w.sideOf(pv.path), rect.height))
              : null,
            anchor: w.anchor,
          }; }"""
    )
    check(
        "views_019 ctrl-held candidate mark sits at the pointed signal's nearest sample",
        p0["shown"] and p0["path"] == VEL_M and p0["isSample"]
        and abs(p0["tick"] - tgt["clickTick"]) <= 2
        and p0["yErr"] is not None and p0["yErr"] < 1.5,
        p0,
    )

    # ── [test->app~views_019~1] the mark follows the pointer ──
    tgt2 = next(
        (c for c in probe_targets(VEL_M) if abs(c["clickTick"] - tgt["clickTick"]) > 4), None
    )
    check("views_019 second probe spot found", tgt2 is not None, tgt2)
    if tgt2 is None:
        tgt2 = tgt  # same-spot fallback: dependent checks fail honestly
    page.mouse.move(*tgt2["at"])
    page.wait_for_timeout(80)
    moved = cwidget_eval("(w) => w.preview && { path: w.preview.path, tick: w.preview.tick }")
    check(
        "views_019 the candidate follows the pointer",
        bool(moved) and moved["path"] == VEL_M
        and moved["tick"] != p0["tick"]
        and abs(moved["tick"] - tgt2["clickTick"]) <= 2,
        (p0["tick"], moved, tgt2["clickTick"]),
    )

    # ── [test->app~views_019~1] the mark transfers with the pointed trace ──
    tgt_s = require_target(VEL_S, "views_019 probe spot on the second signal found")
    page.mouse.move(*tgt_s["at"])
    page.wait_for_timeout(80)
    transferred = cwidget_eval("(w) => w.preview && w.preview.path")
    check("views_019 the candidate transfers with the emphasis", transferred == VEL_S, transferred)

    # ── [test->app~views_019~1] releasing the anchor modifier removes the
    #    mark and leaves the anchor state as it was — in both directions ──
    page.keyboard.up(ANCHOR_MOD)
    page.wait_for_timeout(80)
    p1 = cwidget_eval(
        "(w) => ({ shown: !w.el.querySelector('.anchor-preview-y').hidden, anchor: w.anchor })"
    )
    check(
        "views_019 Ctrl release removes the mark without dropping an anchor",
        (not p1["shown"]) and p1["anchor"] is None,
        p1,
    )
    ctrl_click(tgt2["at"])  # drop a real anchor (views_017 path)
    page.keyboard.down(ANCHOR_MOD)
    page.mouse.move(*tgt["at"])
    page.wait_for_timeout(80)
    both = cwidget_eval(
        """(w) => ({ pv: !w.el.querySelector('.anchor-preview-y').hidden,
                     ax: !w.el.querySelector('.anchor-line-x').hidden,
                     anchored: !!w.anchor })"""
    )
    check(
        "views_019 the candidate mark coexists with a dropped anchor",
        both["pv"] and both["ax"] and both["anchored"],
        both,
    )
    page.keyboard.up(ANCHOR_MOD)
    page.wait_for_timeout(80)
    kept = cwidget_eval(
        "(w) => ({ shown: !w.el.querySelector('.anchor-preview-y').hidden, anchored: !!w.anchor })"
    )
    check(
        "views_019 Ctrl release leaves the dropped anchor in place",
        (not kept["shown"]) and kept["anchored"],
        kept,
    )

    # ── [test->app~views_019~1] resume clears the mark (the condition ends) ──
    page.keyboard.down(ANCHOR_MOD)
    page.mouse.move(*tgt["at"])
    page.wait_for_timeout(80)
    page.evaluate("() => __cockpit.timeline.resume()")
    page.wait_for_timeout(80)
    gone = cwidget_eval("(w) => !w.el.querySelector('.anchor-preview-y').hidden")
    page.keyboard.up(ANCHOR_MOD)
    check("views_019 resume clears the candidate mark", gone is False, gone)

    # ── [test->app~views_004~1] the widget launcher adds an empty plot and
    #    an empty table at unoccupied lattice positions ──
    n0 = page.evaluate("() => { let n = 0; __cockpit.forEachWidget(() => n++); return n; }")
    page.click(".launcher-fab")
    page.click(".launcher-menu [data-workspace='new-plot']")
    page.click(".launcher-fab")
    page.click(".launcher-menu [data-workspace='new-table']")
    geo = page.evaluate(
        """(n0) => {
          const all = [];
          __cockpit.forEachWidget(w => all.push({ id: w.cfg.id, type: w.toJSON().type,
            x: w.cfg.x, y: w.cfg.y, w: w.cfg.w, h: w.cfg.h,
            empty: w.cfg.signals.length === 0,
            hint: w.el.querySelector('.plot-empty-hint')
              ? !w.el.querySelector('.plot-empty-hint').hidden : null }));
          const added = all.slice(n0);
          const overlap = (a, b) =>
            a.x < b.x + b.w && b.x < a.x + a.w && a.y < b.y + b.h && b.y < a.y + a.h;
          const overlaps = added.some(a => all.some(b => b.id !== a.id && overlap(a, b)));
          return { added, overlaps,
                   menuHidden: document.querySelector('.launcher-menu').hidden }; }""",
        n0,
    )
    added = geo["added"]
    check(
        "views_004 launcher adds an empty plot + table on the lattice, unoccupied",
        len(added) == 2
        and added[0]["type"] == "plot" and added[1]["type"] == "table"
        and all(a["empty"] for a in added)
        and all(a[k] % 50 == 0 for a in added for k in ("x", "y", "w", "h"))
        and not geo["overlaps"]
        and added[0]["hint"] is True
        and geo["menuHidden"],
        geo,
    )

    # ── [test->app~views_004~1] a drop onto the launcher-added plot traces it ──
    new_plot_id = added[0]["id"]
    drop_signal(page, U32_S, widget_id=new_plot_id)
    joined = widget_eval(
        page, new_plot_id,
        "(w) => ({ sigs: [...w.cfg.signals], hintHidden: w.el.querySelector('.plot-empty-hint').hidden })",
    )
    check(
        "views_004 a drop onto the launcher-added plot traces it",
        joined["sigs"] == [U32_S] and joined["hintHidden"],
        joined,
    )

    # ── watch panel rows are drag sources (chrome affordance — the drop
    #    behaviors they feed are views_004's) ──
    drag = page.evaluate(
        """(path) => {
          const row = [...document.querySelectorAll('.watch-row')]
            .find(r => r.dataset.path === path);
          const handle = row?.querySelector('.watch-drag');
          if (!handle || handle.draggable !== true) return { ok: false };
          const dt = new DataTransfer();
          handle.dispatchEvent(new DragEvent('dragstart', { dataTransfer: dt, bubbles: true }));
          return { ok: true, payload: dt.getData('text/x-signal') }; }""",
        VEL_S,
    )
    check(
        "watch row drags with the signal payload from its name region",
        drag["ok"] and drag["payload"] == VEL_S,
        drag,
    )
    drop_signal(page, VEL_S, widget_id=new_plot_id)
    sigs2 = widget_eval(page, new_plot_id, "(w) => [...w.cfg.signals]")
    check("watch-row drag joins an existing plot on drop", sigs2 == [U32_S, VEL_S], sigs2)
    nw0 = page.evaluate("() => { let n = 0; __cockpit.forEachWidget(() => n++); return n; }")
    drop_signal(page, VEL_M, at=(300, 90))
    nw1 = page.evaluate("() => { let n = 0; __cockpit.forEachWidget(() => n++); return n; }")
    check("watch-row drag onto empty canvas creates a plot", nw1 == nw0 + 1, (nw0, nw1))

    # ── UI zoom hotkeys (chrome ergonomics, unspecced like the render
    #    cell): devmock path = body CSS zoom, persisted. LAST in the batch —
    #    a zoomed body would skew every later real-mouse coordinate. ──
    page.keyboard.down("Control")
    page.keyboard.press("=")
    page.keyboard.up("Control")
    z1 = page.evaluate("() => document.body.style.zoom")
    check("ui zoom in: Ctrl+'=' scales the UI", z1 == "1.1", z1)
    restart(page, wait_js="() => window.__cockpit !== undefined")
    z2 = page.evaluate("() => document.body.style.zoom")
    check("ui zoom persists across a restart", z2 == "1.1", z2)
    page.keyboard.down("Control")
    page.keyboard.press("-")
    page.keyboard.up("Control")
    z3 = page.evaluate("() => document.body.style.zoom")
    check("ui zoom out: Ctrl+'-' steps back to exactly 1", z3 == "", z3)
    page.keyboard.down("Control")
    page.keyboard.press("-")
    page.keyboard.up("Control")
    z4 = page.evaluate("() => document.body.style.zoom")
    check("ui zoom out below 1 applies the fractional factor", z4 == "0.91", z4)
    page.keyboard.down("Control")
    page.keyboard.press("0")
    page.keyboard.up("Control")
    z5 = page.evaluate("() => document.body.style.zoom")
    check("ui zoom resets with Ctrl+'0'", z5 == "", z5)

    # ── Ctrl+wheel: UI zoom everywhere EXCEPT over a paused plot, where the
    #    wheel belongs to the views_009 range gesture ──
    page.evaluate(
        "() => document.body.dispatchEvent(new WheelEvent('wheel',"
        " { ctrlKey: true, deltaY: -120, bubbles: true, cancelable: true }))"
    )
    zw = page.evaluate("() => document.body.style.zoom")
    check("ui zoom: Ctrl+wheel up scales the UI", zw == "1.1", zw)
    page.evaluate("() => __cockpit.timeline.pause()")
    zw2 = page.evaluate(
        """() => { const c = document.querySelector('.plot-canvas');
          c.dispatchEvent(new WheelEvent('wheel',
            { ctrlKey: true, deltaY: -120, bubbles: true, cancelable: true }));
          return document.body.style.zoom; }"""
    )
    check("ui zoom: Ctrl+wheel over a paused plot leaves UI zoom alone", zw2 == "1.1", zw2)
    page.evaluate("() => __cockpit.timeline.resume()")
    page.keyboard.down("Control")
    page.keyboard.press("0")
    page.keyboard.up("Control")

    # ── a deliberate disconnect ends the session: the persisted port is
    #    cleared so the next boot cannot auto-reconnect ──
    page.evaluate("() => __cockpit.api.connect('COM8')")
    page.evaluate("() => __cockpit.api.disconnect()")
    port_pref = page.evaluate(
        "() => JSON.parse(localStorage.getItem('cockpit.config.v1'))['cockpit.session.port'] ?? null"
    )
    check("conn: deliberate disconnect clears the persisted session port", port_pref is None, port_pref)

    # ── reject dialog keyboard contract: focus lands on the dismiss action;
    #    Escape dismisses ──
    page.goto(URL.replace("state=matched", "state=rejected"))
    page.wait_for_function("() => window.__cockpit !== undefined")
    page.evaluate("() => __cockpit.api.loadElf('mock.elf')")
    page.evaluate("() => __cockpit.api.listSignals('')")
    page.wait_for_function("() => __cockpit.store.gate === 'matched'")
    page.evaluate("() => __cockpit.addWatch('task1msRuns', 200)")
    page.evaluate("() => __cockpit.commit().catch(() => {})")
    page.wait_for_selector(".reject-dialog")
    dismiss_focused = page.evaluate(
        "() => document.activeElement !== null && 'dismiss' in document.activeElement.dataset"
    )
    check("reject dialog focuses its dismiss action", dismiss_focused, dismiss_focused)
    page.keyboard.press("Escape")
    scrim_gone = page.evaluate("() => !document.querySelector('.reject-scrim')")
    check("reject dialog dismisses on Escape", scrim_gone)

    # ═══ batch 14 (QA): reconnect races, paused-reconnect deferral, zoom
    #     hotkeys vs focused editors ═══

    # ── [test->app~conn_001~1] the P1 race: "Reconnect now" lands while a
    #    poll tick is parked inside its listPorts await; the stale tick must
    #    NOT fire a second connect (its teardown would kill the fresh
    #    session), and its aftermath must not clobber "connected" ──
    fresh_boot(page)

    # ── the empty-state drop zone glows under a signal drag (and clears
    #    when the drag moves off) ──
    glow = page.evaluate(
        """() => { const dt = new DataTransfer(); dt.setData('text/x-signal', 'task1msRuns');
          const zone = document.querySelector('.empty-drop');
          zone.dispatchEvent(new DragEvent('dragover', { dataTransfer: dt, bubbles: true }));
          const on = zone.classList.contains('empty-drop--over');
          const ws = document.querySelector('.workspace');
          ws.dispatchEvent(new DragEvent('dragover', { dataTransfer: dt, bubbles: true }));
          return { on, off: !zone.classList.contains('empty-drop--over') }; }"""
    )
    check("empty-state drop zone highlights under a signal drag", glow["on"] and glow["off"], glow)

    # ── keyboard: Enter on a focused signal row toggles its watch ──
    page.evaluate("() => document.querySelector('.signal-row').focus()")
    page.keyboard.press("Enter")
    row_watched = page.evaluate(
        """() => { const p = document.querySelector('.signal-row').dataset.path;
          const w = __cockpit.store.watched.has(p);
          if (w) __cockpit.removeWatch(p);
          return w; }"""
    )
    check("keyboard: Enter on a focused signal row toggles its watch", row_watched, row_watched)

    add_plot_with(page, ["task1msRuns"], period=200)
    wait_for_samples(page, "task1msRuns")

    # ── keyboard: Enter on a focused widget title opens the rename editor ──
    page.evaluate("() => document.querySelector('.widget-title').focus()")
    page.keyboard.press("Enter")
    editor_open = page.evaluate("() => !!document.querySelector('.widget-title-edit')")
    check("keyboard: Enter on a focused widget title opens the rename editor", editor_open, editor_open)
    page.keyboard.press("Escape")

    page.evaluate("() => window.__devmockConn.pull()")
    page.wait_for_function("() => __cockpit.store.connection.state === 'lost'")
    page.evaluate(
        """() => {
          const orig = __cockpit.api.listPorts.bind(__cockpit.api);
          window.__portsGate = { entries: 0 };
          window.__portsGate.promise = new Promise((res) => (window.__portsGate.release = res));
          let armed = true;
          __cockpit.api.listPorts = async () => {
            window.__portsGate.entries++;
            if (armed) {
              armed = false;
              window.__portsGate.entered = true;
              await window.__portsGate.promise;
              __cockpit.api.listPorts = orig;
            }
            return orig();
          };
        }"""
    )
    page.wait_for_function("() => window.__portsGate.entered === true", timeout=4000)
    # Mid-await: replug and click "Reconnect now" IN THE SAME TASK — the
    # manual attempt must win before any poll tick can observe the port.
    connects0 = page.evaluate(
        """() => {
          const c0 = window.__devmockConnects || 0;
          window.__devmockConn.replug();
          document.querySelector('[data-act=reconnect]')?.click();
          return c0;
        }"""
    )
    page.wait_for_function(
        "() => __cockpit.store.connection.state === 'connected'", timeout=6000
    )
    # Release the parked tick; a stale-firing connect would hit a transient
    # failure (the Windows first-open shape) and clobber the session.
    page.evaluate(
        "() => { window.__devmockConn.replug({ failConnects: 1 }); window.__portsGate.release(); }"
    )
    page.wait_for_timeout(1200)
    after = page.evaluate(
        f"""() => ({{
          state: __cockpit.store.connection.state,
          gate: __cockpit.store.gate,
          connects: (window.__devmockConnects || 0) - {connects0},
        }})"""
    )
    check(
        "conn_001 stale poll tick never fires a second connect over the fresh session",
        after["state"] == "connected" and after["gate"] == "matched" and after["connects"] == 1,
        after,
    )
    h0 = page.evaluate("() => __cockpit.histories.get('task1msRuns')?.size || 0")
    raced_flow = True
    try:
        page.wait_for_function(
            f"() => (__cockpit.histories.get('task1msRuns')?.size || 0) > {h0}", timeout=8000
        )
    except Exception:
        raced_flow = False
    h1 = page.evaluate("() => __cockpit.histories.get('task1msRuns')?.size || 0")
    check("conn_001 stream keeps flowing through the raced reconnect", raced_flow and h1 > h0, (h0, h1))

    # ── [test->app~conn_001~1] + views_008: reconnect while PAUSED defers
    #    the recommit — the frozen inspection stays honest until resume ──
    fresh_boot(page)
    add_plot_with(page, [VEL_M], period=20)
    page.wait_for_function(
        f"() => (__cockpit.histories.get({VEL_M!r})?.size || 0) > 400", timeout=8000
    )
    page.evaluate("() => __cockpit.timeline.pause()")
    frozen = page.evaluate(
        f"""() => {{
          const h = __cockpit.histories.get({VEL_M!r});
          const win = __cockpit.timeline.get().window;
          const tick = h.tickAtOrBefore((win[0] + win[1]) / 2);
          let w = null; __cockpit.forEachWidget(x => {{ w = w || x; }});
          w.anchor = {{ path: {VEL_M!r}, tick, value: h.valueAt(tick) }};
          w.renderAnchor();
          return {{ tick, value: h.valueAt(tick), size: h.size, newest: h.newestTick() }};
        }}"""
    )
    installs_b = page.evaluate("() => (window.__devmockInstalls || []).length")
    page.evaluate("() => window.__devmockConn.pull()")
    page.wait_for_function("() => __cockpit.store.connection.state === 'lost'")
    # Baseline AFTER the pull: paused catch-up appends legitimately grow the
    # history until the stream dies; frozen-ness is asserted from here on.
    at_pull = page.evaluate(
        f"""() => {{
          const h = __cockpit.histories.get({VEL_M!r});
          return {{ size: h.size, newest: h.newestTick() }};
        }}"""
    )
    page.evaluate("() => window.__devmockConn.replug()")
    page.wait_for_function(
        "() => __cockpit.store.connection.state === 'connected'", timeout=8000
    )
    page.wait_for_timeout(1200)  # room for a (wrong) eager recommit to land
    paused_state = page.evaluate(
        f"""() => {{
          const h = __cockpit.histories.get({VEL_M!r});
          let w = null; __cockpit.forEachWidget(x => {{ w = w || x; }});
          return {{
            installs: (window.__devmockInstalls || []).length,
            size: h.size, newest: h.newestTick(),
            anchorHeld: !!w.anchor,
            readout: h.valueAt({frozen['tick']}),
          }};
        }}"""
    )
    check(
        "conn_001 paused reconnect defers the recommit (no install, histories frozen)",
        paused_state["installs"] == installs_b
        and paused_state["size"] == at_pull["size"]
        and paused_state["newest"] == at_pull["newest"],
        (installs_b, at_pull, paused_state),
    )
    check(
        "views_008 frozen readout still matches the frozen history after reconnect",
        paused_state["readout"] == frozen["value"] and paused_state["anchorHeld"],
        (frozen["value"], paused_state["readout"]),
    )
    page.evaluate("() => __cockpit.timeline.resume()")
    page.wait_for_function(
        f"() => (window.__devmockInstalls || []).length > {installs_b}", timeout=6000
    )
    page.wait_for_timeout(900)  # settle: room for any duplicate install
    resumed = page.evaluate(
        f"""() => {{
          let w = null; __cockpit.forEachWidget(x => {{ w = w || x; }});
          return {{
            installs: (window.__devmockInstalls || []).length - {installs_b},
            anchorHeld: !!w.anchor,
          }};
        }}"""
    )
    check(
        "conn_001 resume fires the deferred recommit exactly once and releases the anchor",
        resumed["installs"] == 1 and not resumed["anchorHeld"],
        resumed,
    )
    page.wait_for_function(
        f"() => (__cockpit.histories.get({VEL_M!r})?.size || 0) > 100", timeout=8000
    )

    # ── zoom hotkeys vs a focused title editor (capture-phase handler):
    #    Ctrl+'-' zooms while typing still reaches the editor ──
    wid14 = page.evaluate(
        "() => { const w = __cockpit.addWidget({ type: 'plot', signals: [] }); return w.cfg.id; }"
    )
    page.evaluate(
        """(wid) => {
          let w = null; __cockpit.forEachWidget(x => { if (x.cfg.id === wid) w = x; });
          w.el.querySelector('.widget-title').click();
        }""",
        wid14,
    )
    page.wait_for_selector(".widget-title-edit")
    page.keyboard.type("My plot")
    page.keyboard.down("Control")
    page.keyboard.press("-")
    page.keyboard.up("Control")
    zoom_in_editor = page.evaluate("() => document.body.style.zoom")
    typed = page.evaluate("() => document.querySelector('.widget-title-edit')?.value")
    check(
        "ui zoom works while the title editor is focused",
        zoom_in_editor == "0.91" and typed == "My plot",
        (zoom_in_editor, typed),
    )
    page.keyboard.type("!")
    typed2 = page.evaluate("() => document.querySelector('.widget-title-edit')?.value")
    check("typing still reaches the title editor after a zoom combo", typed2 == "My plot!", typed2)
    page.keyboard.press("Escape")
    page.keyboard.down("Control")
    page.keyboard.press("0")
    page.keyboard.up("Control")


    # ═══ CPU load widget ═══
    fresh_boot(page)

    # ── [test->app~views_021~1] the launcher adds the preset
    # ── [test->app~views_020~1] empty before
    #    any sample ──
    page.click(".launcher-fab")
    cpu0 = page.evaluate(
        """() => {
          document.querySelector(".launcher-menu [data-workspace='new-cpuload']").click();
          let w = null; __cockpit.forEachWidget(x => { if (x.toJSON().type === 'cpuload') w = x; });
          if (!w) return null;
          return {
            id: w.cfg.id,
            wedges: w.toJSON().wedges,
            title: w.el.querySelector('.widget-title').textContent,
            empty: w.el.classList.contains('cpu-widget--empty'),
            emptyShown: getComputedStyle(w.el.querySelector('.cpu-empty')).display !== 'none',
            centre: w.el.querySelector('.cpu-idle-pct').textContent,
            pcts: [...w.el.querySelectorAll('.cpu-pct')].map(e => e.textContent),
            watched: w.cfg.signals.every(p => __cockpit.store.watched.get(p)?.period_cycles === 200),
            noNaN: !w.el.textContent.includes('NaN'),
          };
        }"""
    )
    preset = [
        {"path": f"app_cpuLoad_data.taskTime_us[{i}]", "label": lab,
         "role": "idle" if lab == "idle" else "task"}
        for i, lab in enumerate(["other", "idle", "1 ms", "10 ms", "200 ms", "usb", "server"])
    ] + [{"path": "HW_ADC_data.irqTime_us", "label": "cycle ISR", "role": "interrupt"}]
    check(
        "views_020 launcher adds a CPU load widget holding the preset, watched at 10 ms",
        cpu0 is not None and cpu0["wedges"] == preset and cpu0["title"] == "CPU load"
        and cpu0["watched"],
        cpu0,
    )
    check(
        "views_020 empty state before any sample: no share shown, no NaN",
        cpu0 is not None and cpu0["empty"] and cpu0["emptyShown"] and cpu0["centre"] == "—"
        and all(p == "—" for p in cpu0["pcts"]) and cpu0["noNaN"],
        cpu0,
    )
    zero = page.evaluate(
        "() => __cockpit.cpuLoad.shares(['task', 'idle', 'interrupt'], [0, 0, 0])"
    )
    check("views_020 T = 0 yields no shares", zero is None, zero)

    # ── [test->app~views_020~1] shares match the devmock's known rates ──
    cpu_id = cpu0["id"]
    page.wait_for_function(
        "() => (__cockpit.histories.get('HW_ADC_data.irqTime_us')?.size || 0) > 200",
        timeout=8000,
    )
    page.wait_for_timeout(300)
    rates = {"other": 0.05, "idle": 0.40, "1 ms": 0.15, "10 ms": 0.08,
             "200 ms": 0.02, "usb": 0.10, "server": 0.20}
    isr = 0.45
    expected = {lab: r * (1 - isr) for lab, r in rates.items()}
    expected["cycle ISR"] = isr
    live = widget_eval(
        page, cpu_id,
        """(w) => { w.refresh(); return {
          empty: w.el.classList.contains('cpu-widget--empty'),
          rows: [...w.el.querySelectorAll('.cpu-legend-row')].map(r => [
            r.querySelector('.cpu-label').textContent,
            parseFloat(r.querySelector('.cpu-pct').textContent)]),
          centre: w.el.querySelector('.cpu-idle-pct').textContent,
          sum: w.shares.reduce((a, s) => a + s, 0),
        }; }""",
    )
    rows_ok = len(live["rows"]) == 8 and all(
        abs(pct - expected[lab] * 100) <= 0.15 for lab, pct in live["rows"]
    )
    check(
        "views_020 each wedge's share matches the counter arithmetic, summing to 100 %",
        not live["empty"] and rows_ok and abs(live["sum"] - 1) < 1e-9,
        (live, expected),
    )
    centre = live["centre"]
    check(
        "views_020 the centre shows the idle share",
        abs(float(centre.replace("%", "")) - expected["idle"] * 100) <= 0.15,
        centre,
    )

    # ── [test->app~views_020~1] a counter wrapping past 2^32 keeps its share
    #    (the devmock's idle counter wraps at 45 s, inside the 30 s strip;
    #    columns whose window overlaps the 56.2-57.2 s server burst are
    #    excluded) ──
    wrap = widget_eval(
        page, cpu_id,
        """(w) => {
          const h = __cockpit.histories.get('app_cpuLoad_data.taskTime_us[1]');
          let wrapped = null;
          for (let i = 1; i < h.size; i++) {
            if (h.valueAtIndex(i) < h.valueAtIndex(i - 1)) { wrapped = h.tickAtIndex(i); break; }
          }
          const cols = w.strip.filter((s, k) => s && (w.stripTicks[k] < 56100 || w.stripTicks[k] > 58300));
          const idle = cols.map(s => s[1]);
          return { wrapped, n: cols.length, min: Math.min(...idle), max: Math.max(...idle) };
        }""",
    )
    check(
        "views_020 a counter wrap inside the strip keeps every window's idle share",
        wrap["wrapped"] is not None and wrap["n"] >= 250
        and abs(wrap["min"] - expected["idle"]) < 1e-4
        and abs(wrap["max"] - expected["idle"]) < 1e-4,
        wrap,
    )
    wrap_fn = page.evaluate(
        "() => __cockpit.cpuLoad.shares(['idle', 'task', 'interrupt'],"
        " [((5 - (2 ** 32 - 395)) % 2 ** 32 + 2 ** 32) % 2 ** 32, 600, 100])"
    )
    check(
        "views_020 shares from a wrapped delta",
        wrap_fn is not None and abs(wrap_fn[0] - 0.4 * 0.9) < 1e-12
        and abs(wrap_fn[2] - 0.1) < 1e-12,
        wrap_fn,
    )

    # ── [test->app~views_022~1] hovering a wedge shows its label and share
    #    and highlights its legend row; hovering a legend row does the same ──
    page.locator(f"[data-widget-id='{cpu_id}']").scroll_into_view_if_needed()
    at = widget_eval(
        page, cpu_id,
        """(w) => {
          const r = w.el.querySelector('.cpu-donut-canvas').getBoundingClientRect();
          const rad = Math.min(r.width, r.height) / 2 - 4;
          const ring = Math.max(10, rad * 0.28);
          const i = w.cfg.wedges.findIndex(x => x.label === 'server');
          const before = w.shares.slice(0, i).reduce((a, s) => a + s, 0);
          const mid = (before + w.shares[i] / 2) * 2 * Math.PI - Math.PI / 2;
          return [r.left + r.width / 2 + Math.cos(mid) * (rad - ring / 2),
                  r.top + r.height / 2 + Math.sin(mid) * (rad - ring / 2)];
        }""",
    )
    page.mouse.move(*at)
    READ_HOVER = """(w) => ({
      tip: w.el.querySelector('.cpu-tooltip').hidden ? null
        : w.el.querySelector('.cpu-tooltip').textContent,
      rows: [...w.el.querySelectorAll('.cpu-legend-row--hover')].map(r =>
        [r.querySelector('.cpu-label').textContent, r.querySelector('.cpu-pct').textContent]),
    })"""
    hov = widget_eval(page, cpu_id, READ_HOVER)
    check(
        "views_022 a hovered wedge shows its label and share and highlights its legend row",
        hov["tip"] is not None and len(hov["rows"]) == 1 and hov["rows"][0][0] == "server"
        and hov["tip"] == f"server {hov['rows'][0][1]}"
        and abs(float(hov["rows"][0][1].replace("%", "")) - 11.0) <= 0.15,
        hov,
    )
    page.hover(f"[data-widget-id='{cpu_id}'] .cpu-legend-row[data-role='idle']")
    hov2 = widget_eval(page, cpu_id, READ_HOVER)
    check(
        "views_022 a hovered legend row highlights it and shows its wedge's tooltip",
        hov2["tip"] is not None and len(hov2["rows"]) == 1 and hov2["rows"][0][0] == "idle"
        and hov2["tip"] == f"idle {hov2['rows'][0][1]}",
        hov2,
    )
    page.mouse.move(5, 5)

    # ── [test->app~views_022~1] hovering a strip column scrubs the donut to
    #    that window, with a relative-time readout; leaving returns to live
    #    (the devmock's 56.2-57.2 s server burst drops idle to ~5.5 %) ──
    sx = widget_eval(
        page, cpu_id,
        """(w) => {
          const r = w.el.querySelector('.cpu-strip').getBoundingClientRect();
          const k = w.stripTicks.indexOf(57200);
          if (k < 0) return null;
          const col = 300 - w.strip.length + k;
          return [r.left + (col + 0.5) * r.width / 300, r.top + r.height / 2];
        }""",
    )
    READ_SHOWN = """(w) => {
      w.paint();
      const when = w.el.querySelector('.cpu-when');
      const idleShare = w.shares ? w.shares.reduce((a, s, i) =>
        a + (w.cfg.wedges[i].role === 'idle' ? s : 0), 0) : null;
      const rel = (dt) => `${dt < 0 ? '\\u2212' : ''}${(Math.abs(dt) / 1000).toFixed(1)} s`;
      const col = w.scrubCol === null ? -1 : w.scrubCol - (300 - w.strip.length);
      return {
        headline: w.el.querySelector('.cpu-idle-pct').textContent,
        expect: idleShare === null ? null : `${(idleShare * 100).toFixed(1)} %`,
        idleShare,
        colIdle: col >= 0 && w.strip[col] ? w.strip[col].reduce((a, s, i) =>
          a + (w.cfg.wedges[i].role === 'idle' ? s : 0), 0) : null,
        mode: when.hidden ? 'live' : when.dataset.mode,
        when: when.hidden ? null : when.textContent,
        rel: col >= 0 ? rel(w.stripTicks[col] - w.liveEnd) : null,
        hasCrosshair: !!when.querySelector('svg'),
      };
    }"""
    scrub = None
    if sx is not None:
        page.mouse.move(*sx)
        scrub = widget_eval(page, cpu_id, READ_SHOWN)
    check(
        "views_022 a hovered strip column scrubs the headline to its idle share, with the readout",
        scrub is not None and scrub["mode"] == "scrub"
        and scrub["colIdle"] is not None and abs(scrub["idleShare"] - scrub["colIdle"]) < 1e-12
        and scrub["headline"] == scrub["expect"] and scrub["idleShare"] < 0.15
        and scrub["when"] == scrub["rel"] and scrub["when"].startswith("−"),
        (sx, scrub),
    )
    page.mouse.move(5, 5)
    left = widget_eval(page, cpu_id, READ_SHOWN)
    check(
        "views_022 leaving the strip returns the donut to live",
        left["mode"] == "live" and abs(left["idleShare"] - expected["idle"]) < 1e-3,
        left,
    )

    # ── [test->app~views_022~1] the shared cursor drives the donut, the strip
    #    hover wins over it, and clearing it returns to live ──
    page.evaluate("() => __cockpit.setCursorTick(57200)")
    page.evaluate(f"async () => {{ {SETTLE_CURSOR_JS} }}")
    cur = widget_eval(page, cpu_id, READ_SHOWN)
    at_cursor = widget_eval(
        page, cpu_id,
        "(w) => { const s = w.sharesAt(57200); return s && s[1]; }",
    )
    cur_rel = widget_eval(
        page, cpu_id,
        "(w) => { const dt = 57200 - w.liveEnd; return `${dt < 0 ? '\\u2212' : ''}${(Math.abs(dt) / 1000).toFixed(1)} s`; }",
    )
    check(
        "views_022 the shared cursor shows the window ending at the cursor, marked cursor-driven",
        cur["mode"] == "cursor" and cur["hasCrosshair"] and cur["when"] == cur_rel
        and at_cursor is not None and abs(cur["idleShare"] - at_cursor) < 1e-12
        and cur["idleShare"] < 0.15,
        (cur, at_cursor, cur_rel),
    )
    if sx is not None:
        page.mouse.move(*sx)
    over = widget_eval(page, cpu_id, READ_SHOWN)
    page.mouse.move(5, 5)
    back = widget_eval(page, cpu_id, READ_SHOWN)
    page.evaluate("() => __cockpit.clearCursor()")
    page.evaluate(f"async () => {{ {SETTLE_CURSOR_JS} }}")
    cleared = widget_eval(page, cpu_id, READ_SHOWN)
    check(
        "views_022 the strip hover wins over the cursor; the cursor resumes after it, live after clear",
        over["mode"] == "scrub" and back["mode"] == "cursor"
        and cleared["mode"] == "live" and abs(cleared["idleShare"] - expected["idle"]) < 1e-3,
        (over, back, cleared),
    )


    # ── [test->app~views_021~1] label, role, and removal edits survive a
    #    restart ──
    page.click(f"[data-widget-id='{cpu_id}'] [data-axesconfig]")
    page.wait_for_selector(".axes-popover--wide")
    label_input = page.locator(
        ".axes-popover .axes-row[data-path='app_cpuLoad_data.taskTime_us[0]'] [data-wedgelabel]"
    )
    label_input.fill("misc")
    label_input.press("Enter")
    page.click(".axes-popover .axes-row[data-path='app_cpuLoad_data.taskTime_us[5]'] [data-role='idle']")
    page.click(".axes-popover .axes-row[data-path='app_cpuLoad_data.taskTime_us[4]'] [data-deselect]")
    page.keyboard.press("Escape")
    edited = widget_eval(page, cpu_id, "(w) => w.toJSON().wedges")
    restart(
        page, load_elf=True,
        wait_js="() => { let n = 0; __cockpit.forEachWidget(w => { if (w.toJSON().type === 'cpuload') n++; }); return n === 1; }",
    )
    restored = widget_eval(page, cpu_id, "(w) => w && w.toJSON().wedges")
    want = [dict(e) for e in preset if e["label"] != "200 ms"]
    want[0]["label"] = "misc"
    want[4]["role"] = "idle"
    check(
        "views_020 wedge label, role, and removal edits survive a restart",
        edited == want and restored == want,
        (edited, restored),
    )

    # ═══ widget selection and removal ═══
    sel_plot = add_plot_with(page, [VEL_M, U32_S], period=200)
    sel_table = page.evaluate(
        "(p) => { const w = __cockpit.addWidget({ type: 'table', signals: [] }); w.addSignal(p); return w.cfg.id; }",
        U32_S,
    )
    sel_cpu = page.evaluate(
        "() => { let id = null; __cockpit.forEachWidget(w => { if (w.toJSON().type === 'cpuload') id = w.cfg.id; }); return id; }"
    )

    def grip(wid):
        loc = page.locator(f"[data-widget-id='{wid}'] .widget-head")
        loc.scroll_into_view_if_needed()
        loc.click(position={"x": 8, "y": 12})

    def selected_ids():
        return page.evaluate(
            "() => [...document.querySelectorAll('.widget--selected')].map(e => e.dataset.widgetId)"
        )

    # ── [test->app~views_023~1] a click selects; another click moves the
    #    mark; empty canvas clears it ──
    grip(sel_plot)
    s1 = selected_ids()
    grip(sel_cpu)
    s2 = selected_ids()
    border = page.evaluate(
        "(id) => getComputedStyle(document.querySelector(`[data-widget-id='${id}']`)).borderTopColor",
        sel_cpu,
    )
    empty_at = page.evaluate(
        """() => {
          const g = document.querySelector('.widget-grid');
          g.scrollTo(0, 0);
          const r = g.getBoundingClientRect();
          let right = 0;
          __cockpit.forEachWidget(w => { right = Math.max(right, w.cfg.x + w.cfg.w); });
          return [r.left + right + 25, r.top + 25];
        }"""
    )
    page.mouse.click(*empty_at)
    s3 = selected_ids()
    check(
        "views_023 click selects a widget (accent border), moves to the next, clears on empty canvas",
        s1 == [sel_plot] and s2 == [sel_cpu] and s3 == [] and "rgba" in border,
        (s1, s2, s3, border, empty_at),
    )

    # ── [test->app~views_023~1] Delete in the title editor or an input edits
    #    text; the selected widget stays ──
    grip(sel_plot)
    page.click(f"[data-widget-id='{sel_plot}'] .widget-title")
    page.wait_for_selector(".widget-title-edit")
    page.keyboard.type("ab")
    page.keyboard.press("ArrowLeft")
    page.keyboard.press("Delete")
    typed = page.evaluate("() => document.querySelector('.widget-title-edit')?.value")
    page.keyboard.press("Escape")
    page.fill(".picker-search input", "xyz")
    page.focus(".picker-search input")
    page.keyboard.press("Home")
    page.keyboard.press("Delete")
    search = page.input_value(".picker-search input")
    page.fill(".picker-search input", "*")
    still = page.evaluate(
        "(id) => !!document.querySelector(`[data-widget-id='${id}']`)", sel_plot
    )
    check(
        "views_023 Delete while editing a title or typing in an input edits text; the widget stays",
        typed == "a" and search == "yz" and still and selected_ids() == [sel_plot],
        (typed, search, still, selected_ids()),
    )

    # ── [test->app~views_023~1] Delete removes the selected widget; signals
    #    no other widget holds leave the watch list ──
    grip(sel_plot)
    page.keyboard.press("Delete")
    after_plot = page.evaluate(
        """([pid, vel, u32]) => ({
          gone: !document.querySelector(`[data-widget-id='${pid}']`),
          vel: __cockpit.store.watched.has(vel),
          u32: __cockpit.store.watched.has(u32),
          sel: document.querySelectorAll('.widget--selected').length,
        })""",
        [sel_plot, VEL_M, U32_S],
    )
    grip(sel_cpu)
    page.keyboard.press("Delete")
    after_cpu = page.evaluate(
        """(cid) => ({
          gone: !document.querySelector(`[data-widget-id='${cid}']`),
          cpuWatched: [...__cockpit.store.watched.keys()].filter(p =>
            p.startsWith('app_cpuLoad_data') || p === 'HW_ADC_data.irqTime_us'),
        })""",
        sel_cpu,
    )
    keys = page.evaluate(
        "() => [__cockpit.platform.removeKeysFor('MacIntel'), __cockpit.platform.removeKeysFor('Win32')]"
    )
    check(
        "views_023 Delete removes the selected plot and CPU load widget, releasing unheld watches",
        after_plot == {"gone": True, "vel": False, "u32": True, "sel": 0}
        and after_cpu["gone"] and after_cpu["cpuWatched"] == []
        and keys == [["Delete", "Backspace"], ["Delete"]],
        (after_plot, after_cpu, keys),
    )

    # ── [test->app~views_023~1] the menu's Remove widget is the same
    #    removal: the table's now-unshared signal leaves the watch list ──
    page.click(f"[data-widget-id='{sel_table}'] [data-axesconfig]")
    page.click(".axes-popover [data-removewidget]")
    after_menu = page.evaluate(
        """([tid, u32]) => ({
          gone: !document.querySelector(`[data-widget-id='${tid}']`),
          u32: __cockpit.store.watched.has(u32),
        })""",
        [sel_table, U32_S],
    )
    check(
        "views_023 the menu's Remove widget releases the watches no other widget holds",
        after_menu == {"gone": True, "u32": False},
        after_menu,
    )

    run_command_widget(page)
    run_sequence_widget(page)
    run_sequence_runs(page)
    run_export(page)
    run_firmware_update(page)


def run_command_widget(page):
    """The Command widget batch (app~views_024), on a fresh boot."""
    fresh_boot(page)
    page.wait_for_function("() => __cockpit.store.motorInfo !== null")
    page.click(".launcher-fab")
    page.click(".launcher-menu [data-workspace='new-command']")
    cmd_id = page.evaluate(
        "() => { let id = null; __cockpit.forEachWidget(w => { if (w.toJSON().type === 'command') id = w.cfg.id; }); return id; }"
    )
    cmd_sel = f"[data-widget-id='{cmd_id}']"
    cmd_state = """(w) => ({
        mode: w.cfg.mode,
        unit: w.el.querySelector('[data-unit]').textContent,
        limitUnit: w.el.querySelector('[data-limitunit]').textContent,
        bound: w.el.querySelector('[data-bound]').textContent,
        setpoint: w.el.querySelector('[data-setpoint]').value,
        limit: w.el.querySelector('[data-limit]').value,
        limitPlaceholder: w.el.querySelector('[data-limit]').placeholder,
        disabled: [...w.el.querySelectorAll('[data-setpoint], [data-limit], [data-send], [data-stop]')].map(e => e.disabled),
        modesDisabled: [...w.el.querySelectorAll('[data-mode]')].every(b => b.disabled),
        verdict: w.el.querySelector('[data-verdict]').textContent,
        rejected: w.el.querySelector('[data-verdict]').classList.contains('cmd-verdict--rejected'),
        offline: !w.el.querySelector('[data-offline]').hidden,
        title: w.el.querySelector('.widget-title').textContent,
        saved: w.toJSON(),
    })"""

    def wait_verdict():
        page.wait_for_function(
            "(sel) => { const v = document.querySelector(sel + ' [data-verdict]').textContent;"
            " return v !== '' && v !== 'sending…'; }",
            arg=cmd_sel,
            timeout=5000,
        )

    # ── [test->app~views_024~1] the launcher adds the widget: off, no
    #    setpoint, Send live on the connected session ──
    c0 = widget_eval(page, cmd_id, cmd_state)
    check(
        "views_024 launcher adds a Command widget: off, fields idle, Send and Stop live, no verdict",
        c0 is not None and c0["mode"] == "MODE_OFF" and c0["title"] == "Command"
        and c0["disabled"] == [True, True, False, False] and c0["verdict"] == "" and not c0["offline"]
        and c0["unit"] == "—" and c0["bound"] == "no setpoint",
        c0,
    )

    # ── [test->app~views_024~1] the torque method relabels to Nm bounded by
    #    the maximum torque; a velocity method to rad/s by the maximum
    #    velocity (the devmock's MotorInfo) ──
    page.click(f"{cmd_sel} [data-mode='MODE_FOC_TORQUE']")
    ct = widget_eval(page, cmd_id, cmd_state)
    page.click(f"{cmd_sel} [data-mode='MODE_FOC_VELOCITY']")
    cv = widget_eval(page, cmd_id, cmd_state)
    check(
        "views_024 torque relabels to Nm / Nm/s bounded at 0.825; velocity to rad/s / rad/s² at 18",
        ct["unit"] == "Nm" and ct["limitUnit"] == "Nm/s" and ct["bound"] == "≤ 0.825 Nm"
        and cv["unit"] == "rad/s" and cv["limitUnit"] == "rad/s²" and cv["bound"] == "≤ 18 rad/s"
        and cv["disabled"] == [False, False, False, False],
        (ct, cv),
    )
    field_of = "(w) => [w.cfg.setpoint, w.el.querySelector('[data-setpoint]').value, w.cfg.limit, w.el.querySelector('[data-limit]').value]"
    page.fill(f"{cmd_sel} [data-setpoint]", "30")
    page.press(f"{cmd_sel} [data-setpoint]", "Enter")
    clamped = widget_eval(page, cmd_id, field_of)
    page.fill(f"{cmd_sel} [data-limit]", "50")
    page.press(f"{cmd_sel} [data-limit]", "Enter")
    page.click(f"{cmd_sel} [data-mode='MODE_SINUSOIDAL']")
    samekind = widget_eval(page, cmd_id, field_of)
    page.click(f"{cmd_sel} [data-mode='MODE_FOC_TORQUE']")
    rekinded = widget_eval(page, cmd_id, field_of)
    check(
        "views_024 a setpoint past the rating holds at the rating; a same-kind mode keeps the values; a new kind starts from zero",
        clamped[:2] == [18, "18"] and samekind == [18, "18", 50, "50"] and rekinded == [0, "0", 0, ""],
        (clamped, samekind, rekinded),
    )
    # Enter commits and re-syncs the field under focus; Escape reverts.
    page.fill(f"{cmd_sel} [data-setpoint]", "abc")
    page.press(f"{cmd_sel} [data-setpoint]", "Enter")
    bad = widget_eval(page, cmd_id, field_of)
    page.fill(f"{cmd_sel} [data-setpoint]", "0.3")
    page.press(f"{cmd_sel} [data-setpoint]", "Escape")
    reverted = widget_eval(page, cmd_id, field_of)
    page.fill(f"{cmd_sel} [data-limit]", "0")
    page.press(f"{cmd_sel} [data-limit]", "Enter")
    step = widget_eval(page, cmd_id, field_of)
    check(
        "views_024 a non-number re-syncs to the held value, Escape reverts typing, a zero limit shows as step",
        bad[:2] == [0, "0"] and reverted[:2] == [0, "0"] and step[2:] == [0, ""],
        (bad, reverted, step),
    )

    # ── [test->app~views_024~1] Send with 5 rad/s and a zero limit sends one
    #    setpoint at 0 µs, 5 rad/s, limit 0; the verdict reads accepted ──
    page.click(f"{cmd_sel} [data-mode='MODE_FOC_VELOCITY']")
    page.fill(f"{cmd_sel} [data-setpoint]", "5")
    page.press(f"{cmd_sel} [data-setpoint]", "Enter")
    page.fill(f"{cmd_sel} [data-limit]", "")
    page.press(f"{cmd_sel} [data-limit]", "Enter")
    page.click(f"{cmd_sel} [data-send]")
    wait_verdict()
    sent = page.evaluate("() => window.__devmockLastCommand")
    cs = widget_eval(page, cmd_id, cmd_state)
    check(
        "views_024 Send 5 rad/s step sends the mode with one setpoint {0 µs, 5 rad/s, limit 0}; accepted",
        sent == {"mode": "MODE_FOC_VELOCITY", "setpoints": [{"t_us": 0, "rate_limit": 0, "velocity_radps": 5}]}
        and cs["verdict"] == "accepted" and not cs["rejected"]
        and cs["limit"] == "" and cs["limitPlaceholder"] == "step",
        (sent, cs),
    )

    # ── [test->app~views_024~1] a rejected command shows the board's cause;
    #    a negative limit holds at zero (the devmock injects the rejection) ──
    page.fill(f"{cmd_sel} [data-limit]", "-1")
    page.press(f"{cmd_sel} [data-limit]", "Enter")
    negative = widget_eval(page, cmd_id, field_of)
    page.evaluate("() => { window.__devmockRejectNext = 'setpoint exceeds the motor rating'; }")
    page.click(f"{cmd_sel} [data-send]")
    wait_verdict()
    cr = widget_eval(page, cmd_id, cmd_state)
    check(
        "views_024 a negative limit holds at zero; a rejected command shows its cause beside Send",
        negative[2:] == [0, ""] and cr["verdict"] == "setpoint exceeds the motor rating" and cr["rejected"],
        (negative, cr),
    )
    # ── [test->app~views_024~1] Stop goes out while a Send is in flight;
    #    the later send's verdict stands ──
    page.evaluate("() => { window.__devmockCommandDelayMs = 400; window.__devmockCommands = []; }")
    page.click(f"{cmd_sel} [data-send]")
    inflight = widget_eval(
        page, cmd_id, "(w) => [w.el.querySelector('[data-send]').disabled, w.el.querySelector('[data-stop]').disabled]"
    )
    page.click(f"{cmd_sel} [data-stop]")
    page.wait_for_function("() => window.__devmockCommands.length === 2")
    page.wait_for_timeout(600)
    page.evaluate("() => { window.__devmockCommandDelayMs = 0; }")
    order = page.evaluate("() => window.__devmockCommands.map(c => c.mode)")
    cf = widget_eval(page, cmd_id, cmd_state)
    check(
        "views_024 Stop stays live while a Send is in flight and goes out after it; the verdict is the Stop's",
        inflight == [True, False] and order == ["MODE_FOC_VELOCITY", "MODE_OFF"]
        and cf["verdict"] == "accepted" and cf["disabled"][2:] == [False, False],
        (inflight, order, cf["verdict"]),
    )
    # ── [test->app~views_024~1] Stop sends MODE_OFF with no setpoints in one
    #    press; the selected mode and setpoint stay ──
    page.evaluate("() => { window.__devmockLastCommand = null; }")
    page.click(f"{cmd_sel} [data-stop]")
    wait_verdict()
    stop = page.evaluate("() => window.__devmockLastCommand")
    cst = widget_eval(page, cmd_id, cmd_state)
    check(
        "views_024 Stop sends MODE_OFF with no setpoints in one press; the mode and setpoint stay",
        stop == {"mode": "MODE_OFF", "setpoints": []} and cst["verdict"] == "accepted"
        and cst["mode"] == "MODE_FOC_VELOCITY" and cst["setpoint"] == "5",
        (stop, cst),
    )
    page.click(f"{cmd_sel} [data-mode='MODE_OFF']")
    page.click(f"{cmd_sel} [data-send]")
    wait_verdict()
    off = page.evaluate("() => window.__devmockLastCommand")
    check(
        "views_024 off sends MODE_OFF with no setpoints and clears the previous verdict",
        off == {"mode": "MODE_OFF", "setpoints": []}
        and widget_eval(page, cmd_id, cmd_state)["verdict"] == "accepted",
        off,
    )

    # ── [test->app~views_024~1] the position method relabels the setpoint to
    #    rad bounded at the maximum position and shows the velocity-limit,
    #    acceleration-limit and velocity-at-the-point fields, zero read as
    #    max, step, and stop; Send carries all three ──
    pos_state = """(w) => ({
        unit: w.el.querySelector('[data-unit]').textContent,
        bound: w.el.querySelector('[data-bound]').textContent,
        limitLabel: w.el.querySelector('[data-limitlabel]').textContent,
        limitUnit: w.el.querySelector('[data-limitunit]').textContent,
        shown: [...w.el.querySelectorAll('[data-extra]')].map(f => !f.hidden && f.offsetParent !== null),
        placeholders: ['[data-limit]', '[data-accel]', '[data-atpoint]'].map(s => w.el.querySelector(s).placeholder),
        values: ['[data-setpoint]', '[data-limit]', '[data-accel]', '[data-atpoint]'].map(s => w.el.querySelector(s).value),
        disabled: ['[data-accel]', '[data-atpoint]'].map(s => w.el.querySelector(s).disabled),
        saved: w.toJSON(),
    })"""
    page.click(f"{cmd_sel} [data-mode='MODE_FOC_POSITION']")
    cp0 = widget_eval(page, cmd_id, pos_state)
    check(
        "views_024 position relabels to rad bounded at 62.83 and shows velocity, acceleration, and velocity-at-the-point limits (max / step / stop)",
        cp0["unit"] == "rad" and cp0["bound"] == "≤ 62.83 rad" and cp0["limitLabel"] == "velocity limit"
        and cp0["limitUnit"] == "rad/s" and cp0["shown"] == [True, True]
        and cp0["placeholders"] == ["max", "step", "stop"] and cp0["values"] == ["0", "", "", ""]
        and cp0["disabled"] == [False, False],
        cp0,
    )

    def fill(field, text):
        page.fill(f"{cmd_sel} {field}", text)
        page.press(f"{cmd_sel} {field}", "Enter")

    fill("[data-setpoint]", "100")
    fill("[data-limit]", "30")
    fill("[data-atpoint]", "25")
    over = widget_eval(page, cmd_id, pos_state)["values"]
    fill("[data-setpoint]", "6.283")
    fill("[data-limit]", "10")
    fill("[data-accel]", "50")
    rebounded = widget_eval(page, cmd_id, pos_state)
    check(
        "views_024 position bounds: setpoint at 62.83, velocity limit at 18, velocity at the point at the limit",
        over == ["62.83", "18", "", "18"]
        and rebounded["values"] == ["6.283", "10", "50", "10"]
        and {k: rebounded["saved"][k] for k in ("mode", "setpoint", "limit", "accel", "at_point")}
        == {"mode": "MODE_FOC_POSITION", "setpoint": 6.283, "limit": 10, "accel": 50, "at_point": 10},
        (over, rebounded),
    )
    page.click(f"{cmd_sel} [data-send]")
    wait_verdict()
    sent = page.evaluate("() => window.__devmockLastCommand")
    check(
        "views_024 Send under the position method carries the position, velocity limit, acceleration limit, and velocity at the point",
        sent == {"mode": "MODE_FOC_POSITION", "setpoints": [{
            "t_us": 0, "rate_limit": 10, "position_rad": 6.283,
            "accel_limit_radps2": 50, "velocity_at_point_radps": 10}]}
        and widget_eval(page, cmd_id, cmd_state)["verdict"] == "accepted",
        sent,
    )
    page.click(f"{cmd_sel} [data-mode='MODE_FOC_VELOCITY']")
    cv2 = widget_eval(page, cmd_id, pos_state)
    check(
        "views_024 a velocity method hides the position limits and reads the rate limit, zero a step",
        cv2["shown"] == [False, False] and cv2["limitLabel"] == "rate limit" and cv2["placeholders"][0] == "step",
        cv2,
    )

    # ── + views_004/023: a signal drop on the widget is ignored, its menu
    #    offers removal only, Delete inside its inputs edits text ──
    watched0 = page.evaluate("() => __cockpit.store.watched.size")
    drop_signal(page, "task1msRuns", widget_id=cmd_id)
    page.click(f"{cmd_sel} [data-axesconfig]")
    popover = page.evaluate(
        "() => ({ title: document.querySelector('.axes-popover .axes-title')?.textContent,"
        " rows: document.querySelectorAll('.axes-popover .axes-row, .axes-popover .axes-rows').length,"
        " remove: !!document.querySelector('.axes-popover [data-removewidget]') })"
    )
    page.keyboard.press("Escape")
    page.click(f"{cmd_sel} [data-mode='MODE_FOC_VELOCITY']")  # off disables the fields
    page.focus(f"{cmd_sel} [data-setpoint]")
    page.keyboard.press("Delete")
    page.keyboard.press("Backspace")
    integ = page.evaluate(
        """([sel, w0]) => ({
          stays: !!document.querySelector(sel),
          widgets: document.querySelectorAll('.widget').length,
          watchedDelta: __cockpit.store.watched.size - w0,
        })""",
        [cmd_sel, watched0],
    )
    check(
        "views_024 a drop is ignored, the menu is remove-only, Delete in a field keeps the widget",
        popover == {"title": "Widget", "rows": 0, "remove": True}
        and integ == {"stays": True, "widgets": 1, "watchedDelta": 0},
        (popover, integ),
    )

    # ── [test->app~views_024~1] disconnected, the fields and Send are
    #    unavailable; reconnected, the last mode, setpoint, and limit show ──
    page.click(f"{cmd_sel} [data-mode='MODE_FOC_VELOCITY']")
    page.fill(f"{cmd_sel} [data-setpoint]", "5")
    page.press(f"{cmd_sel} [data-setpoint]", "Enter")
    page.fill(f"{cmd_sel} [data-limit]", "50")
    page.press(f"{cmd_sel} [data-limit]", "Enter")
    page.evaluate("() => window.__devmockConn.pull()")
    page.wait_for_function("() => __cockpit.store.connection.state === 'lost'")
    cd = widget_eval(page, cmd_id, cmd_state)
    page.evaluate("() => { window.__devmockConn.replug(); return __cockpit.api.connect('COM8'); }")
    page.wait_for_function("() => __cockpit.store.connection.state === 'connected'")
    cc = widget_eval(page, cmd_id, cmd_state)
    check(
        "views_024 disconnected disables the mode, fields, Send, and Stop; reconnected restores them with the values",
        cd["disabled"] == [True, True, True, True] and cd["modesDisabled"] and cd["offline"]
        and cc["disabled"] == [False, False, False, False] and not cc["offline"]
        and cc["mode"] == "MODE_FOC_VELOCITY" and cc["setpoint"] == "5" and cc["limit"] == "50",
        (cd, cc),
    )

    # ── [test->app~views_024~1] + views_004: mode, setpoint, and limit are
    #    workspace configuration, restored on restart ──
    restart(
        page,
        wait_js="() => { let n = 0; __cockpit.forEachWidget(w => { if (w.toJSON().type === 'command') n++; }); return n === 1; }",
    )
    cp = widget_eval(page, cmd_id, cmd_state)
    check(
        "views_024 the widget's mode, setpoint, and limit survive a restart",
        cp is not None and cp["saved"]["mode"] == "MODE_FOC_VELOCITY" and cp["saved"]["setpoint"] == 5
        and cp["saved"]["limit"] == 50 and cp["setpoint"] == "5" and cp["limit"] == "50",
        cp,
    )

def run_sequence_widget(page):
    """The Sequence widget batch (app~views_025..027), on a fresh boot."""
    fresh_boot(page)
    page.wait_for_function("() => __cockpit.store.motorInfo !== null")
    page.click(".launcher-fab")
    page.click(".launcher-menu [data-workspace='new-sequence']")
    seq_id = page.evaluate(
        "() => { let id = null; __cockpit.forEachWidget(w => { if (w.toJSON().type === 'sequence') id = w.cfg.id; }); return id; }"
    )
    seq_sel = f"[data-widget-id='{seq_id}']"
    # A traced plot below it, so the timeline has a sample time to mark.
    add_plot_with(page, ["task1msRuns"], period=200)
    wait_for_samples(page, "task1msRuns")
    page.locator(f"{seq_sel} .seq-canvas").scroll_into_view_if_needed()
    seq_state = """(w) => ({
        mode: w.cfg.mode,
        duration: w.cfg.duration_ms,
        points: w.cfg.points,
        selected: w.selected,
        unit: w.el.querySelector('[data-unit]').textContent,
        title: w.el.querySelector('.widget-title').textContent,
        hint: !w.el.querySelector('[data-hint]').hidden,
        tip: w.el.querySelector('.seq-tip').hidden ? null : [w.el.querySelector('[data-tip-t]').value,
          w.el.querySelector('[data-tip-value]').value, w.el.querySelector('[data-tip-valueunit]').textContent],
        verdict: w.el.querySelector('[data-verdict]').textContent,
        rejected: w.el.querySelector('[data-verdict]').classList.contains('cmd-verdict--rejected'),
        run: w.run,
        disabled: [...w.el.querySelectorAll('[data-run], [data-stop]')].map(b => b.disabled),
        offline: !w.el.querySelector('[data-offline]').hidden,
        names: [...w.el.querySelectorAll('[data-load] option')].map(o => o.value).filter(Boolean),
    })"""

    def px(t_ms, value):
        return widget_eval(page, seq_id, "(w, a) => w.clientPxOf(a[0], a[1])", [t_ms, value])

    def drag(frm, to):
        page.mouse.move(*frm)
        page.mouse.down()
        page.mouse.move(to[0], to[1], steps=6)
        page.mouse.up()

    def wait_verdict():
        page.wait_for_function(
            "(sel) => { const v = document.querySelector(sel + ' [data-verdict]').textContent;"
            " return v !== '' && v !== 'sending…'; }",
            arg=seq_sel,
            timeout=5000,
        )

    # ── [test->app~views_025~1] the launcher adds an empty editor under the
    #    velocity method, bounded by the reported maximum velocity ──
    s0 = widget_eval(page, seq_id, seq_state)
    check(
        "views_025 launcher adds a Sequence widget: velocity method, 2000 ms, no points, hint shown",
        s0 is not None and s0["mode"] == "MODE_FOC_VELOCITY" and s0["duration"] == 2000
        and s0["points"] == [] and s0["unit"] == "rad/s · ±18" and s0["title"] == "Sequence"
        and s0["hint"] and s0["disabled"] == [False, False],
        s0,
    )

    # ── [test->app~views_025~1] click adds a point at the pointer; drag
    #    moves it; past the maximum it holds at the maximum; past the next
    #    point's time it holds at that time ──
    page.mouse.click(*px(200, 8))
    s1 = widget_eval(page, seq_id, seq_state)
    near = lambda p, t, v: abs(p["t_ms"] - t) <= 4 and abs(p["value"] - v) <= 0.25
    check(
        "views_025 a click at (200 ms, 8 rad/s) adds a selected point there with its tooltip",
        len(s1["points"]) == 1 and near(s1["points"][0], 200, 8) and s1["selected"] == 0
        and s1["tip"] is not None and s1["tip"][2] == "rad/s"
        and s1["tip"][0] == str(s1["points"][0]["t_ms"]) and not s1["hint"],
        s1,
    )
    p0 = s1["points"][0]
    drag(px(p0["t_ms"], p0["value"]), px(300, 12))
    s2 = widget_eval(page, seq_id, seq_state)
    p0 = s2["points"][0]
    drag(px(p0["t_ms"], p0["value"]), px(300, 30))
    s3 = widget_eval(page, seq_id, seq_state)
    check(
        "views_025 a drag to (300 ms, 12 rad/s) moves the point; past the maximum it holds at 18",
        near(p0, 300, 12) and s3["points"][0]["value"] == 18 and abs(s3["points"][0]["t_ms"] - 300) <= 4,
        (s2["points"], s3["points"]),
    )
    page.mouse.click(*px(600, 5))
    p0 = widget_eval(page, seq_id, "(w) => w.cfg.points[0]")
    drag(px(p0["t_ms"], p0["value"]), px(900, p0["value"]))
    s4 = widget_eval(page, seq_id, seq_state)
    check(
        "views_025 a second point at 600 ms; the first dragged past it holds at 600 ms, order kept",
        len(s4["points"]) == 2 and s4["points"][0]["t_ms"] == 600 and near(s4["points"][1], 600, 5)
        and s4["points"][0]["t_ms"] <= s4["points"][1]["t_ms"],
        s4["points"],
    )
    # The selected point's tooltip edits its rate limit; Delete removes
    # the point (not the widget).
    p1 = s4["points"][1]
    page.mouse.click(*px(p1["t_ms"], p1["value"]))
    page.fill(f"{seq_sel} [data-tip-limit]", "25")
    page.press(f"{seq_sel} [data-tip-limit]", "Enter")
    limited = widget_eval(page, seq_id, "(w) => [w.selected, w.cfg.points[1].limit]")
    page.focus(f"{seq_sel} .seq-canvas")
    page.keyboard.press("Delete")
    s5 = widget_eval(page, seq_id, seq_state)
    check(
        "views_025 the tooltip sets the selected point's limit; Delete removes the point, the widget stays",
        limited == [1, 25] and s5 is not None and len(s5["points"]) == 1 and s5["selected"] is None,
        (limited, s5 and s5["points"]),
    )
    # A held Delete removes the selected point once; the repeats and a
    # Delete with nothing selected leave the widget in place.
    widget_eval(page, seq_id, "(w) => w.setPoints([...w.cfg.points, { t_ms: 1500, value: 3, limit: 0 }, { t_ms: 1700, value: 4, limit: 0 }])")
    page.mouse.click(*px(1500, 3))
    page.focus(f"{seq_sel} .seq-canvas")
    for _ in range(4):
        page.keyboard.down("Delete")
    page.keyboard.up("Delete")
    held = widget_eval(page, seq_id, "(w) => w ? w.cfg.points.map(p => p.t_ms) : null")
    page.keyboard.press("Delete")
    page.keyboard.press("Delete")
    still = widget_eval(page, seq_id, "(w) => w ? w.cfg.points.length : null")
    check(
        "views_025 a held Delete removes the selected point once; Delete with no point selected keeps the widget",
        held == [s5["points"][0]["t_ms"], 1700] and still == 2,
        (held, still),
    )
    widget_eval(page, seq_id, "(w) => w.setPoints(w.cfg.points.slice(0, 1))")

    # ── [test->app~views_025~1] the tooltip's time and value fields move the
    #    selected point as a drag does, a value past the maximum held at it ──
    p0 = s5["points"][0]
    page.mouse.click(*px(p0["t_ms"], p0["value"]))
    page.fill(f"{seq_sel} [data-tip-t]", "250")
    page.press(f"{seq_sel} [data-tip-t]", "Enter")
    page.fill(f"{seq_sel} [data-tip-value]", "9")
    page.press(f"{seq_sel} [data-tip-value]", "Enter")
    typed = widget_eval(
        page, seq_id,
        "(w) => [w.selected, w.cfg.points[0], w.el.querySelector('[data-tip-t]').value, w.el.querySelector('[data-tip-value]').value]",
    )
    page.fill(f"{seq_sel} [data-tip-value]", "30")
    page.press(f"{seq_sel} [data-tip-value]", "Enter")
    over = widget_eval(page, seq_id, "(w) => [w.cfg.points[0].value, w.el.querySelector('[data-tip-value]').value]")
    check(
        "views_025 typing 250 and 9 into the tooltip moves the point to (250 ms, 9 rad/s); 30 holds at 18",
        typed == [0, {"t_ms": 250, "value": 9, "limit": 0}, "250", "9"] and over == [18, "18"],
        (typed, over),
    )

    # ── [test->app~views_025~1] the hold and the ramp: (0, 0) and (200 ms,
    #    10 rad/s) step at 200 ms; a 50 rad/s² limit ramps from 0 at 200 ms
    #    to 10 at 400 ms ──
    traj = widget_eval(
        page, seq_id,
        """(w) => {
          w.setPoints([{ t_ms: 0, value: 0, limit: 0 }, { t_ms: 200, value: 10, limit: 0 }]);
          const s0 = w.series;
          const [ts0, vs0] = s0.values;
          const step = [vs0[199], vs0[200], vs0[300]];
          w.refresh();
          const cached = w.series === s0;
          w.setPoints([{ t_ms: 0, value: 0, limit: 0 }, { t_ms: 200, value: 10, limit: 50 }]);
          const [ts, vs] = w.series.values;
          return { step, cached, edited: w.series !== s0, step_ms: w.series.step_ms,
                   rate: w.series.fn === __cockpit.sequence.rateTrajectory,
                   ramp: [vs[200], vs[300], vs[399], vs[400], vs[401]] };
        }""",
    )
    check(
        "views_025 the drawn hold steps at 200 ms; a 50 rad/s² limit draws a ramp from 0 at 200 ms to 10 at 400 ms, recomputed only on an edit",
        traj["step"] == [0, 10, 10] and traj["ramp"][0] == 0 and abs(traj["ramp"][1] - 5) <= 1e-6
        and traj["ramp"][2] < 10 and abs(traj["ramp"][3] - 10) <= 1e-6 and abs(traj["ramp"][4] - 10) <= 1e-6
        and traj["cached"] and traj["edited"] and traj["rate"] and traj["step_ms"] == 1,
        traj,
    )

    # ── [test->app~views_025~1] the torque method relabels the vertical
    #    axis to Nm bounded by the maximum torque (and starts empty) ──
    #    A mode of the same kind keeps the points; another kind clears them,
    #    confirmed first, Keep leaving mode and points as they were.
    confirm_of = "(w) => w.el.querySelector('[data-confirm]').hidden ? null : w.el.querySelector('[data-confirm-text]').textContent"
    page.click(f"{seq_sel} [data-mode='MODE_SINUSOIDAL']")
    same = widget_eval(page, seq_id, "(w) => [w.cfg.mode, w.cfg.points.length]")
    page.click(f"{seq_sel} [data-mode='MODE_FOC_VELOCITY']")
    page.click(f"{seq_sel} [data-mode='MODE_FOC_TORQUE']")
    asked = [widget_eval(page, seq_id, confirm_of), widget_eval(page, seq_id, "(w) => [w.cfg.mode, w.cfg.points.length]")]
    page.click(f"{seq_sel} [data-confirm-keep]")
    kept = [widget_eval(page, seq_id, confirm_of), widget_eval(page, seq_id, "(w) => [w.cfg.mode, w.cfg.points.length]")]
    page.click(f"{seq_sel} [data-mode='MODE_FOC_TORQUE']")
    page.click(f"{seq_sel} [data-confirm-clear]")
    st = widget_eval(page, seq_id, seq_state)
    page.click(f"{seq_sel} [data-mode='MODE_FOC_VELOCITY']")
    check(
        "views_025 a same-kind mode keeps the points; the torque method asks, Keep keeps, Clear relabels to Nm ±0.825 with no points",
        same == ["MODE_SINUSOIDAL", 2]
        and asked == ["a new setpoint kind clears 2 points", ["MODE_FOC_VELOCITY", 2]]
        and kept == [None, ["MODE_FOC_VELOCITY", 2]]
        and st["unit"] == "Nm · ±0.825" and st["mode"] == "MODE_FOC_TORQUE" and st["points"] == [],
        (same, asked, kept, st),
    )

    # ── [test->app~views_026~1] Run sends one Command with every point in
    #    order and a stop at the duration; accepted, the chart marker follows
    #    the reported elapsed time and holds once the board reports not running ──
    widget_eval(
        page, seq_id,
        "(w) => { w.setDuration(1000); w.setPoints([{ t_ms: 0, value: 0, limit: 0 }, { t_ms: 200, value: 10, limit: 50 }, { t_ms: 700, value: 0, limit: 0 }]); }",
    )
    newest0 = page.evaluate("() => __cockpit.timeline.globalNewest()")
    page.click(f"{seq_sel} [data-run]")
    wait_verdict()
    newest1 = page.evaluate("() => __cockpit.timeline.globalNewest()")
    sent = page.evaluate("() => window.__devmockLastCommand")
    sr = widget_eval(page, seq_id, seq_state)
    check(
        "views_026 Run sends the editor's mode, every point in time order, and a stop at the duration; accepted",
        sent == {"mode": "MODE_FOC_VELOCITY", "setpoints": [
            {"t_us": 0, "velocity_radps": 0, "rate_limit": 0},
            {"t_us": 200000, "velocity_radps": 10, "rate_limit": 50},
            {"t_us": 700000, "velocity_radps": 0, "rate_limit": 0},
            {"t_us": 1000000, "stop": {}}]}
        and sr["verdict"] == "accepted" and sr["run"] is not None,
        (sent, sr["verdict"], sr["run"]),
    )
    page.wait_for_function("() => __cockpit.store.telemetry?.sequence_running === true", timeout=3000)
    following = widget_eval(
        page, seq_id,
        "(w) => [w.run.marker_ms, __cockpit.store.telemetry.sequence_elapsed_ms, w.run.running]",
    )
    page.wait_for_function("() => __cockpit.store.telemetry?.sequence_running === false", timeout=5000)
    held0 = widget_eval(page, seq_id, "(w) => [w.run.marker_ms, w.run.running]")
    page.wait_for_timeout(350)
    held1 = widget_eval(page, seq_id, "(w) => [w.run.marker_ms, w.run.running]")
    check(
        "views_026 the marker sits at the reported elapsed time while running, then holds",
        following[0] == following[1] and following[2] and 0 < held0[0] <= 1000
        and held0 == held1 and not held1[1],
        (following, held0, held1),
    )

    # ── [test->app~views_026~1] the shared timeline carries a mark at the
    #    sample time current at acceptance; every plot draws it ──
    marks = page.evaluate("() => __cockpit.timeline.runMarks().map(m => ({ ...m }))")
    page.wait_for_function("() => document.querySelector('.plot-widget .run-mark') !== null", timeout=3000)
    drawn = page.evaluate(
        "() => [...document.querySelectorAll('.plot-widget .run-mark')].map(m => [+m.dataset.tick, m.querySelector('span').textContent])"
    )
    check(
        "views_026 acceptance marks the sample time current on the timeline; the plot draws it labelled",
        len(marks) == 1 and newest0 <= marks[0]["tick"] <= newest1 and marks[0]["label"] == "Sequence"
        and drawn == [[marks[0]["tick"], "Sequence"]],
        (marks, newest0, newest1, drawn),
    )

    # ── [test->app~views_027~1] Save as names the current sequence ──
    page.fill(f"{seq_sel} [data-seqname]", "step 10")
    page.click(f"{seq_sel} [data-saveas]")
    saved = page.evaluate("() => __cockpit.sequence.namedSequences()")

    # ── [test->app~views_026~1] a rejected run shows its cause and no marker ──
    widget_eval(page, seq_id, "(w) => w.setPoints([{ t_ms: 0, value: 1, limit: -1 }])")
    clamped_limit = widget_eval(page, seq_id, "(w) => w.cfg.points[0].limit")
    page.evaluate("() => { window.__devmockRejectNext = 'setpoint exceeds the motor rating'; }")
    page.click(f"{seq_sel} [data-run]")
    wait_verdict()
    rj = widget_eval(page, seq_id, seq_state)
    marks_after = page.evaluate("() => __cockpit.timeline.runMarks().length")
    check(
        "views_026 a rejected run shows its cause, leaves no marker and no new timeline mark; a negative limit holds at zero",
        rj["verdict"] == "setpoint exceeds the motor rating" and rj["rejected"] and rj["run"] is None
        and marks_after == 1 and clamped_limit == 0,
        (rj["verdict"], rj["run"], marks_after, clamped_limit),
    )

    # ── [test->app~views_026~1] Stop sends MODE_OFF with no setpoints ──
    page.click(f"{seq_sel} [data-stop]")
    wait_verdict()
    stop = page.evaluate("() => window.__devmockLastCommand")
    check("views_026 Stop sends MODE_OFF with no setpoints", stop == {"mode": "MODE_OFF", "setpoints": []}, stop)

    # ── [test->app~views_027~1] Load replaces the editor's contents with
    #    the named sequence ──
    widget_eval(page, seq_id, "(w) => { w.setDuration(1500); w.setMode('MODE_SINUSOIDAL'); }")
    page.select_option(f"{seq_sel} [data-load]", "step 10")
    ld = widget_eval(page, seq_id, seq_state)
    check(
        "views_027 Save as then Load after editing restores the saved points, mode, and duration",
        saved == ["step 10"] and ld["points"] == [
            {"t_ms": 0, "value": 0, "limit": 0}, {"t_ms": 200, "value": 10, "limit": 50},
            {"t_ms": 700, "value": 0, "limit": 0}] and ld["duration"] == 1000 and ld["mode"] == "MODE_FOC_VELOCITY",
        (saved, ld["points"], ld["duration"]),
    )

    # ── [test->app~views_027~1] points, limits, mode, duration, and the
    #    named sequences survive a restart; a new widget is offered them ──
    pt = widget_eval(page, seq_id, "(w) => w.cfg.points[1]")
    page.mouse.click(*px(pt["t_ms"], pt["value"]))
    page.fill(f"{seq_sel} [data-tip-limit]", "25")
    page.press(f"{seq_sel} [data-tip-limit]", "Enter")
    restart(
        page,
        wait_js="() => { let n = 0; __cockpit.forEachWidget(w => { if (w.toJSON().type === 'sequence') n++; }); return n === 1; }",
    )
    rs = widget_eval(page, seq_id, seq_state)
    fresh = page.evaluate(
        "() => { const w = __cockpit.addWidget({ type: 'sequence' });"
        " return [...w.el.querySelectorAll('[data-load] option')].map(o => o.value).filter(Boolean); }"
    )
    check(
        "views_027 the sequence and the named library survive a restart; a new widget offers the names",
        rs is not None and rs["mode"] == "MODE_FOC_VELOCITY" and rs["duration"] == 1000
        and rs["points"][1] == {"t_ms": 200, "value": 10, "limit": 25} and len(rs["points"]) == 3
        and rs["names"] == ["step 10"] and fresh == ["step 10"],
        (rs, fresh),
    )

    # ── [test->app~views_026~1] Run and Stop are unavailable disconnected ──
    page.evaluate("() => window.__devmockConn.pull()")
    page.wait_for_function("() => __cockpit.store.connection.state === 'lost'")
    dc = widget_eval(page, seq_id, seq_state)
    page.evaluate("() => { window.__devmockConn.replug(); return __cockpit.api.connect('COM8'); }")
    page.wait_for_function("() => __cockpit.store.connection.state === 'connected'")
    rc = widget_eval(page, seq_id, seq_state)
    check(
        "views_026 disconnected disables Run and Stop; reconnected restores them",
        dc["disabled"] == [True, True] and dc["offline"] and rc["disabled"] == [False, False] and not rc["offline"],
        (dc["disabled"], rc["disabled"]),
    )

    # ── [test->app~views_025~1] the position method relabels the vertical
    #    axis to rad bounded at the maximum position ──
    page.click(f"{seq_sel} [data-mode='MODE_FOC_POSITION']")
    page.click(f"{seq_sel} [data-confirm-clear]")
    sp0 = widget_eval(page, seq_id, seq_state)
    check(
        "views_025 the position method relabels the axis to rad bounded at 62.83",
        sp0["unit"] == "rad · ±62.83" and sp0["mode"] == "MODE_FOC_POSITION",
        sp0["unit"],
    )

    # ── [test->app~views_025~1] the vertical range: the kind's default under
    #    a larger rating, set from its field, held between the farthest point
    #    and the rating, widened by loaded points ──
    def set_range(text):
        page.fill(f"{seq_sel} [data-range]", text)
        page.press(f"{seq_sel} [data-range]", "Enter")
        return widget_eval(page, seq_id, "(w) => [w.el.querySelector('[data-range]').value, w.el.querySelector('[data-unit]').textContent]")

    page.evaluate(
        "() => { __cockpit.store.motorInfo = { ...__cockpit.store.motorInfo, max_position_rad: 6283 };"
        " __cockpit.notify('motorInfo', __cockpit.store.motorInfo); }"
    )
    wide = widget_eval(page, seq_id, "(w) => [w.el.querySelector('[data-range]').value, w.el.querySelector('[data-unit]').textContent]")
    r200 = set_range("200")
    widget_eval(page, seq_id, "(w) => w.setPoints([{ t_ms: 0, value: 150, limit: 0 }])")
    drag(px(0, 150), px(0, 400))
    dragged = widget_eval(page, seq_id, "(w) => w.cfg.points[0].value")
    widget_eval(page, seq_id, "(w) => w.setPoints([{ t_ms: 0, value: 150, limit: 0 }])")
    r20 = set_range("20")
    r_over = set_range("99999")
    r_default = set_range("")
    widget_eval(page, seq_id, "(w) => w.setPoints([{ t_ms: 0, value: 500, limit: 0 }])")
    r_loaded = widget_eval(page, seq_id, "(w) => w.el.querySelector('[data-range]').value")
    kept = page.evaluate(
        "() => { let r = null; __cockpit.forEachWidget(w => { const j = w.toJSON(); if (j.type === 'sequence') r = j.ranges; }); return r; }"
    )
    widget_eval(page, seq_id, "(w) => { w.setPoints([]); w.setRange(NaN); }")
    page.evaluate("() => __cockpit.api.getMotorInfo()")
    page.wait_for_function("() => __cockpit.store.motorInfo?.max_position_rad < 100")
    check(
        "views_025 the range defaults to 62.83 under a 6283 rad rating; set to 200 it bounds a drag; it holds at the farthest point and at the rating; loaded points widen it; the workspace keeps it",
        wide == ["62.83", "rad · ±62.83"] and r200 == ["200", "rad · ±200"] and dragged == 200
        and r20[0] == "150" and r_over[0] == "6283" and r_default[0] == "150" and r_loaded == "500"
        and kept == {"position": 500},
        (wide, r200, dragged, r20, r_over, r_default, r_loaded, kept),
    )

    # ── [test->app~views_025~1] the tooltip edits a point's velocity limit,
    #    acceleration limit, and velocity at the point (zero: max, step, stop) ──
    two_pi = 2 * math.pi
    widget_eval(
        page, seq_id,
        "(w, v) => { w.setDuration(2000); w.setPoints([{ t_ms: 0, value: 0, limit: 0 }, { t_ms: 200, value: v, limit: 0 }]); }",
        two_pi,
    )
    page.mouse.click(*px(200, two_pi))
    tip_state = """(w) => ({
        shown: [...w.el.querySelectorAll('.seq-tip [data-extra]')].map(f => !f.hidden && f.offsetParent !== null),
        placeholders: ['[data-tip-limit]', '[data-tip-accel]', '[data-tip-atpoint]'].map(s => w.el.querySelector(s).placeholder),
        point: w.cfg.points[1],
        selected: w.selected,
    })"""
    tp0 = widget_eval(page, seq_id, tip_state)

    def tip(field, text):
        page.fill(f"{seq_sel} {field}", text)
        page.press(f"{seq_sel} {field}", "Enter")

    tip("[data-tip-limit]", "10")
    tip("[data-tip-accel]", "50")
    tp1 = widget_eval(page, seq_id, tip_state)
    check(
        "views_025 the position tooltip shows the velocity limit, acceleration limit, and velocity at the point (max / step / stop) and edits them",
        tp0["selected"] == 1 and tp0["shown"] == [True, True] and tp0["placeholders"] == ["max", "step", "stop"]
        and tp1["point"] == {"t_ms": 200, "value": two_pi, "limit": 10, "accel": 50},
        (tp0, tp1),
    )

    # ── [test->app~views_025~1] the move: (0, 0) and (200 ms, 2π) at 10 rad/s
    #    and 50 rad/s², stopping on the point, move from 0 at 200 ms at
    #    10 rad/s between 400 and 828 ms reaching 2π at 1028 ms; with a
    #    velocity at the point of 10 rad/s, reaching 2π at 928 ms and holding
    #    10 rad/s (what the chart drew, its series under the position method) ──
    move_of = """(w) => {
        const s = w.series;
        const [ts, vs, ws] = s.values;
        const reach = vs.findIndex((v) => v >= 2 * Math.PI - 1e-6);
        const cruise = ws.slice(401, 828).every((v) => Math.abs(v - 10) < 1e-6);
        return { position: s.fn === __cockpit.sequence.positionTrajectory, step_ms: s.step_ms,
                 start: [vs[200], ws[200], vs[201] > 0], at400: ws[400], cruise, reach,
                 after: [vs[reach + 100], ws[reach + 100]] };
    }"""
    stop_move = widget_eval(page, seq_id, move_of)
    tip("[data-tip-atpoint]", "30")
    held_at = widget_eval(page, seq_id, "(w) => w.cfg.points[1].at_point")
    tip("[data-tip-atpoint]", "10")
    pass_move = widget_eval(page, seq_id, move_of)
    check(
        "views_025 position move stopping on the point: from 0 at 200 ms, 10 rad/s over 400..828 ms, 2 pi at 1028 ms",
        stop_move["position"] and stop_move["step_ms"] == 1
        and stop_move["start"] == [0, 0, True] and abs(stop_move["at400"] - 10) < 1e-6 and stop_move["cruise"]
        and abs(stop_move["reach"] - 1028) <= 1 and abs(stop_move["after"][0] - two_pi) < 1e-9
        and stop_move["after"][1] == 0,
        stop_move,
    )
    check(
        "views_025 position move at 10 rad/s through the point: 2 pi at 928 ms, then 10 rad/s on; velocity at the point held at the limit",
        held_at == 10 and abs(pass_move["reach"] - 928) <= 1 and abs(pass_move["after"][1] - 10) < 1e-6
        and abs(pass_move["after"][0] - (two_pi + 1.0)) < 0.02,
        (held_at, pass_move),
    )

    # ── [test->app~views_026~1] Run under the position method sends each
    #    point's position with its three limits, then the stop ──
    page.click(f"{seq_sel} [data-run]")
    wait_verdict()
    sent = page.evaluate("() => window.__devmockLastCommand")
    check(
        "views_026 Run under the position method sends each position with its velocity limit, acceleration limit, and velocity at the point",
        sent == {"mode": "MODE_FOC_POSITION", "setpoints": [
            {"t_us": 0, "position_rad": 0, "rate_limit": 0, "accel_limit_radps2": 0, "velocity_at_point_radps": 0},
            {"t_us": 200000, "position_rad": two_pi, "rate_limit": 10, "accel_limit_radps2": 50, "velocity_at_point_radps": 10},
            {"t_us": 2000000, "stop": {}}]}
        and widget_eval(page, seq_id, seq_state)["verdict"] == "accepted",
        sent,
    )

    # ── [test->app~views_027~1] a named sequence and the workspace carry the
    #    position limits through a restart ──
    page.fill(f"{seq_sel} [data-seqname]", "move 2pi")
    page.click(f"{seq_sel} [data-saveas]")
    widget_eval(page, seq_id, "(w) => w.setPoints([{ t_ms: 0, value: 1, limit: 0 }])")
    page.select_option(f"{seq_sel} [data-load]", "move 2pi")
    moved = {"t_ms": 200, "value": two_pi, "limit": 10, "accel": 50, "at_point": 10}
    loaded = widget_eval(page, seq_id, "(w) => w.cfg.points")
    restart(
        page,
        wait_js="() => { let n = 0; __cockpit.forEachWidget(w => { if (w.toJSON().type === 'sequence') n++; }); return n >= 1; }",
    )
    rp = widget_eval(page, seq_id, seq_state)
    check(
        "views_027 a named position sequence loads with its limits; the limits and the mode survive a restart",
        loaded[1] == moved and rp is not None and rp["mode"] == "MODE_FOC_POSITION" and rp["points"][1] == moved
        and "move 2pi" in rp["names"],
        (loaded, rp and rp["points"]),
    )


def run_sequence_runs(page):
    """Sequence runs at the edges (app~views_025..027): who owns the run
    marker, Stop in flight, the frame limit, a validated load."""
    fresh_boot(page)
    page.wait_for_function("() => __cockpit.store.motorInfo !== null")
    ids = page.evaluate(
        "() => [0, 1].map(i => __cockpit.addWidget({ type: 'sequence', x: 0, y: i * 400, w: 700, h: 380 }).cfg.id)"
    )
    a, b = ids
    sel_a = f"[data-widget-id='{a}']"
    run_of = "(w) => w.run && { marker: w.run.marker_ms, running: w.run.running }"

    def setup(wid, duration, points, mode="MODE_FOC_VELOCITY"):
        widget_eval(
            page, wid,
            "(w, a) => { w.setPoints([]); w.setMode(a[2]); w.setDuration(a[0]); w.setPoints(a[1]); }",
            [duration, points, mode],
        )

    def run_and_wait(wid):
        widget_eval(page, wid, "(w) => { w.verdict = null; w.runSequence(); }")
        page.wait_for_function(
            "(id) => { let v = null; __cockpit.forEachWidget(w => { if (w.cfg.id === id) v = w.verdict; });"
            " return v && v.text !== 'sending…'; }",
            arg=wid, timeout=5000,
        )

    def wait_running(wid):
        page.wait_for_function(
            "(id) => { let r = false; __cockpit.forEachWidget(w => { if (w.cfg.id === id) r = w.run?.seen && w.run.running; }); return r; }",
            arg=wid, timeout=3000,
        )

    # ── [test->app~views_026~1] a run shorter than a telemetry period is
    #    never reported running: its marker ends at its duration of wall time ──
    setup(a, 50, [{"t_ms": 0, "value": 1, "limit": 0}])
    run_and_wait(a)
    page.wait_for_timeout(400)
    short = widget_eval(page, a, run_of)
    check(
        "views_026 a run shorter than one telemetry period ends its marker at the duration",
        short == {"marker": 50, "running": False},
        short,
    )

    # ── [test->app~views_026~1] two Sequence widgets in turn: the second's
    #    accepted run holds the first's marker, which no later telemetry moves ──
    setup(a, 1500, [{"t_ms": 0, "value": 2, "limit": 0}])
    setup(b, 1500, [{"t_ms": 0, "value": 3, "limit": 0}])
    run_and_wait(a)
    wait_running(a)
    run_and_wait(b)
    held_a = widget_eval(page, a, run_of)
    wait_running(b)
    page.wait_for_timeout(300)
    later_a = widget_eval(page, a, run_of)
    running_b = widget_eval(page, b, run_of)
    check(
        "views_026 a second widget's run holds the first's marker; telemetry moves only the second's",
        held_a is not None and not held_a["running"] and later_a == held_a
        and running_b["running"] and running_b["marker"] > 0,
        (held_a, later_a, running_b),
    )

    # ── [test->app~views_026~1] a disconnect mid-run holds the marker in the
    #    held colour; the verdict stays the run's ──
    run_and_wait(a)
    wait_running(a)
    page.evaluate("() => window.__devmockConn.pull()")
    page.wait_for_function("() => __cockpit.store.connection.state === 'lost'")
    lost = widget_eval(
        page, a,
        "(w) => ({ run: { marker: w.run.marker_ms, running: w.run.running }, verdict: w.verdict.text,"
        " disabled: [...w.el.querySelectorAll('[data-run], [data-stop]')].map(e => e.disabled) })",
    )
    page.evaluate("() => { window.__devmockConn.replug(); return __cockpit.api.connect('COM8'); }")
    page.wait_for_function("() => __cockpit.store.connection.state === 'connected'")
    page.wait_for_timeout(300)
    after = widget_eval(page, a, run_of)
    check(
        "views_026 a disconnect mid-run holds the marker; the verdict stays accepted; Run and Stop go unavailable",
        not lost["run"]["running"] and lost["run"]["marker"] > 0 and lost["verdict"] == "accepted"
        and lost["disabled"] == [True, True] and after == lost["run"],
        (lost, after),
    )

    # ── [test->app~views_026~1] Stop goes out while a Run is in flight ──
    page.evaluate("() => { window.__devmockCommandDelayMs = 400; window.__devmockCommands = []; }")
    page.click(f"{sel_a} [data-run]")
    inflight = widget_eval(
        page, a, "(w) => [w.el.querySelector('[data-run]').disabled, w.el.querySelector('[data-stop]').disabled]"
    )
    page.click(f"{sel_a} [data-stop]")
    page.wait_for_function("() => window.__devmockCommands.length === 2")
    page.wait_for_timeout(600)
    page.evaluate("() => { window.__devmockCommandDelayMs = 0; }")
    order = page.evaluate("() => window.__devmockCommands.map(c => c.setpoints.length)")
    stopped = widget_eval(page, a, "(w) => [w.verdict.text, w.run.running]")
    check(
        "views_026 Stop stays live while a Run is in flight and goes out after it; the Stop's verdict stands, the marker held",
        inflight == [True, False] and order == [2, 0] and stopped == ["accepted", False],
        (inflight, order, stopped),
    )

    # ── [test->app~views_026~1] a sequence over the board's frame is refused
    #    unsent, its cause shown, no marker ──
    many = [{"t_ms": 50 * (i + 1), "value": 1 + i * 0.1, "limit": 10, "accel": 50, "at_point": 5} for i in range(20)]
    setup(a, 1500, many, "MODE_FOC_POSITION")
    page.evaluate("() => { window.__devmockCommands = []; }")
    run_and_wait(a)
    big = widget_eval(page, a, "(w) => [w.verdict.text, w.verdict.rejected, w.run]")
    check(
        "views_026 a sequence over the 448 B frame shows frame too large and runs nothing",
        big[0].startswith("frame too large: ") and big[0].endswith("the board takes 448 B") and big[1]
        and big[2] is None,
        big,
    )

    # ── [test->app~views_027~1] a restored named sequence loads through the
    #    editor's validation: duration, times, values, and limits held ──
    page.evaluate(
        """() => {
          const cfg = JSON.parse(localStorage.getItem('cockpit.config.v1'));
          cfg['cockpit.workspace.v1'].sequences = { bad: { mode: 'MODE_WARP', duration_ms: 1e9,
            points: [{ t_ms: 5e8, value: 99, limit: -3, accel: -2 }, { t_ms: 'x', value: 1 }, null] } };
          localStorage.setItem('cockpit.config.v1', JSON.stringify(cfg));
        }"""
    )
    restart(
        page,
        wait_js="() => { let n = 0; __cockpit.forEachWidget(w => { if (w.toJSON().type === 'sequence') n++; }); return n === 2; }",
    )
    widget_eval(page, a, "(w) => { w.setPoints([]); w.setMode('MODE_FOC_VELOCITY'); }")
    page.wait_for_function("() => __cockpit.store.motorInfo !== null")
    page.select_option(f"{sel_a} [data-load]", "bad")
    bad = widget_eval(page, a, "(w) => ({ mode: w.cfg.mode, duration: w.cfg.duration_ms, points: w.cfg.points })")
    check(
        "views_027 a named sequence loads validated: mode kept, duration at 600 s, the point within the duration, rating, and a zero limit",
        bad == {"mode": "MODE_FOC_VELOCITY", "duration": 600000, "points": [{"t_ms": 600000, "value": 18, "limit": 0}]},
        bad,
    )

    # ── [test->app~views_027~1] Save as onto an existing name replaces it ──
    widget_eval(page, a, "(w) => { w.setDuration(1000); w.setPoints([{ t_ms: 100, value: 1, limit: 0 }]); }")
    page.fill(f"{sel_a} [data-seqname]", "dup")
    page.click(f"{sel_a} [data-saveas]")
    widget_eval(page, a, "(w) => w.setPoints([{ t_ms: 300, value: 4, limit: 0 }])")
    page.fill(f"{sel_a} [data-seqname]", "dup")
    page.click(f"{sel_a} [data-saveas]")
    widget_eval(page, a, "(w) => w.setPoints([])")
    page.select_option(f"{sel_a} [data-load]", "dup")
    dup = [page.evaluate("() => __cockpit.sequence.namedSequences().filter(n => n === 'dup').length"),
           widget_eval(page, a, "(w) => w.cfg.points")]
    check(
        "views_027 Save as onto an existing name replaces that sequence",
        dup == [1, [{"t_ms": 300, "value": 4, "limit": 0}]],
        dup,
    )

    # ── [test->app~views_026~1] a sequence with no points runs as the stop alone ──
    widget_eval(page, a, "(w) => { w.setDuration(800); w.setPoints([]); }")
    run_and_wait(a)
    empty = [page.evaluate("() => window.__devmockLastCommand"), widget_eval(page, a, "(w) => w.verdict.text")]
    check(
        "views_026 Run with no points sends only the stop at the duration",
        empty == [{"mode": "MODE_FOC_VELOCITY", "setpoints": [{"t_us": 800000, "stop": {}}]}, "accepted"],
        empty,
    )

    # ── [test->app~views_024~1] [test->app~views_025~1] no MotorInfo reported:
    #    the Command widget reads rating unknown, the Sequence chart takes its
    #    fixed fallback bound and says so ──
    cmd = page.evaluate("() => __cockpit.addWidget({ type: 'command', x: 720, y: 0, w: 500, h: 250 }).cfg.id")
    page.click(f"[data-widget-id='{cmd}'] [data-mode='MODE_FOC_VELOCITY']")
    page.evaluate("() => { __cockpit.store.motorInfo = null; __cockpit.notify('motorInfo', null); }")
    unrated = [
        widget_eval(page, cmd, "(w) => w.el.querySelector('[data-bound]').textContent"),
        widget_eval(page, a, "(w) => w.el.querySelector('[data-unit]').textContent"),
    ]
    page.evaluate("() => __cockpit.api.getMotorInfo()")
    rated = widget_eval(page, a, "(w) => w.el.querySelector('[data-unit]').textContent")
    check(
        "views_024/025 with no rating reported: rating unknown; the chart bound falls back to ±50",
        unrated == ["rating unknown", "rad/s · ±50 · rating unknown"] and rated == "rad/s · ±18",
        (unrated, rated),
    )

    # ── the devmock's kind-vs-mode row, mirroring the board (fw~conn_server_007):
    #    speed under any driving method, torque and position only under their
    #    own; MODE_OFF takes no value setpoint; the per-setpoint causes first ──
    kinds = page.evaluate(
        """async () => {
          const send = (mode, sp) => __cockpit.api.sendCommand({ mode, setpoints: [{ t_us: 0, rate_limit: 0, ...sp }] })
            .then(v => v.accepted ? 'accepted' : v.cause);
          return [
            await send('MODE_FOC_VELOCITY', { torque_nm: 0.1 }),
            await send('MODE_FOC_TORQUE', { position_rad: 1 }),
            await send('MODE_OFF', { velocity_radps: 1 }),
            await send('MODE_FOC_TORQUE', { velocity_radps: 1 }),
            await send('MODE_FOC_POSITION', { velocity_radps: 1 }),
            await send('MODE_FOC_VELOCITY', { torque_nm: 5 }),
          ];
        }"""
    )
    check(
        "devmock rejects a setpoint kind the mode cannot use, after the per-setpoint causes",
        kinds == ["setpoint kind not for this mode"] * 3 + ["accepted", "accepted", "setpoint exceeds the motor rating"],
        kinds,
    )


def run_export(page):
    """The capture export batch (app~views_028), on a fresh boot."""
    fresh_boot(page)
    page.wait_for_function("() => document.querySelector('.launcher-fab') !== null")

    def parse_csv():
        written = page.evaluate("() => window.__devmockWritten")
        lines = written["text"].rstrip("\n").split("\n")
        return written["path"], lines[0].split(","), [l.split(",") for l in lines[1:]]

    # ── [test->app~views_028~1] Export is unavailable with nothing watched ──
    # The timeline bar shows once a widget exists: an empty plot brings it up.
    page.evaluate("() => __cockpit.addWidget({ type: 'plot', signals: [] })")
    idle = page.evaluate("() => document.querySelector('.timeline-bar [data-export]')?.disabled")
    check("views_028 Export is unavailable while no signal is watched", idle is True, idle)

    # ── [test->app~views_028~1] two signals at different periods over a 1 s
    #    selected range: a row per sample time of either, the other's cell
    #    empty where it did not sample; the header names time_ms and both ──
    page.evaluate(f"() => __cockpit.addWatch({VEL_M!r}, 20)")
    page.evaluate(f"() => __cockpit.addWatch({U32_S!r}, 200)")
    wait_for_samples(page, VEL_M, 3000)
    wait_for_samples(page, U32_S, 200)
    page.evaluate("() => __cockpit.timeline.pause()")
    sel = page.evaluate(
        "(p) => { const [a, b] = __cockpit.timeline.currentWindow();"
        " const t0 = Math.floor(Math.max(a, __cockpit.histories.get(p).tickAtIndex(0)) + 500);"
        " __cockpit.timeline.selectRange(t0, t0 + 1000); return __cockpit.timeline.currentWindow(); }",
        VEL_M,
    )
    expected = page.evaluate(
        """([a, b, pa, pb]) => {
          const ticksOf = (p) => { const h = __cockpit.histories.get(p); const out = [];
            for (let i = h.indexAtOrAfter(a); i < h.size && h.tickAtIndex(i) <= b; i++)
              if (h.valueAtIndex(i) !== null) out.push(h.tickAtIndex(i));
            return out; };
          const ta = ticksOf(pa), tb = ticksOf(pb);
          return { a: ta.length, b: tb.length, union: new Set([...ta, ...tb]).size, bOnly: tb.filter(t => !ta.includes(t)).length };
        }""",
        [sel[0], sel[1], VEL_M, U32_S],
    )
    page.click(".timeline-bar [data-export]")
    page.wait_for_function("() => window.__devmockWritten !== undefined")
    path, header, rows = parse_csv()
    a_cells = sum(1 for r in rows if r[1] != "")
    b_cells = sum(1 for r in rows if r[2] != "")
    times = [float(r[0]) for r in rows]
    check(
        "views_028 a row per sample time of either signal over the selected second, cells empty where unsampled",
        header == ["time_ms", VEL_M, U32_S] and len(rows) == expected["union"]
        and expected["union"] == expected["a"] + expected["bOnly"]
        and a_cells == expected["a"] and b_cells == expected["b"]
        and expected["a"] > 850 and 85 <= expected["b"] <= 101
        and times == sorted(times) and sel[0] <= times[0] and times[-1] <= sel[1]
        and all(len(r) == 3 for r in rows) and path.endswith("capture.csv"),
        (header, len(rows), expected, a_cells, b_cells, path),
    )
    # The cells are the samples: the plot's own reader agrees at each row's
    # time, the f32 at 9 significant digits, the u32 an integer.
    # (The periods' sample groups are staggered, so no row carries both.)
    a_rows = [r for r in rows if r[1] != ""][:20]
    b_rows = [r for r in rows if r[2] != ""][:20]
    agree = page.evaluate(
        """([ar, br, pa, pb]) => {
          const ha = __cockpit.histories.get(pa), hb = __cockpit.histories.get(pb);
          return ar.every(([t, a]) => Math.abs(ha.valueAt(+t) - +a) <= 1e-6 * Math.abs(+a))
            && br.every(([t, , b]) => hb.valueAt(+t) === +b);
        }""",
        [a_rows, b_rows, VEL_M, U32_S],
    )
    check(
        "views_028 each cell is that signal's sample at the row's time (f32 at 9 digits, u32 integral)",
        len(a_rows) == 20 and len(b_rows) == 20 and agree
        and all(r[2].isdigit() for r in b_rows) and all(len(r[1]) <= 16 for r in a_rows),
        (a_rows[:2], b_rows[:2]),
    )

    # ── [test->app~views_028~1] no range selected: the rows span the visible span ──
    #    (checked against the window the export itself used: the live window
    #    moves between any separate read and the click)
    newest = page.evaluate("() => { window.__devmockWritten = undefined; __cockpit.timeline.resume(); return __cockpit.timeline.globalNewest(); }")
    page.wait_for_function(f"() => __cockpit.timeline.globalNewest() > {newest}")
    used = page.evaluate("async () => (await __cockpit.capture.exportCapture()).range")
    span = page.evaluate("() => __cockpit.store.timeline.span_ms")
    _, header2, rows2 = parse_csv()
    times2 = [float(r[0]) for r in rows2]
    check(
        "views_028 with no range selected the rows span the timeline's visible span",
        header2 == header and len(rows2) > len(rows) and abs((used[1] - used[0]) - span) < 1e-6
        # the first row within a 120 ms dropout plus a 10 ms period of the start
        and used[0] <= times2[0] <= used[0] + 130 and times2[-1] <= used[1] and used[1] - times2[-1] <= 300,
        (used, times2[0], times2[-1], len(rows2)),
    )

    # ── [test->app~views_028~1] a cancelled save dialog writes nothing ──
    cancelled = page.evaluate(
        "async () => { window.__devmockWritten = undefined; window.__devmockCancelSave = true;"
        " const r = await __cockpit.capture.exportCapture(); window.__devmockCancelSave = false;"
        " return [r, window.__devmockWritten === undefined]; }"
    )
    check("views_028 a cancelled save dialog writes no file", cancelled == [None, True], cancelled)


BUDGET_FULL = os.environ.get("PCS_RENDER_BUDGET") == "full"
# "off": run the budget scenario for error coverage but skip the numeric
# asserts — software-GL hosts (CI's SwiftShader) measure far under the
# views_015 floor; the spec's budget is a bench/laptop gate. Never silent:
# the skip prints, and draws still must advance (a dead renderer fails
# everywhere).
BUDGET_OFF = os.environ.get("PCS_RENDER_BUDGET") == "off"


def run_firmware_update(page):
    """The Update Firmware action and its dialog (app~views_029, _030)."""
    fresh_boot(page)
    page.wait_for_function("() => __cockpit.store.telemetry !== null")
    bar_btn = ".conn-elf [data-act='update-firmware']"
    enabled = "(sel) => { const b = document.querySelector(sel); return b !== null && !b.disabled; }"
    disabled = "(sel) => document.querySelector(sel)?.disabled === true"
    dialog = "() => document.querySelector('.update-scrim') !== null"
    result = "() => { const r = document.querySelector('.update-scrim [data-result]'); return r && !r.hidden; }"
    result_text = "() => document.querySelector('.update-scrim [data-result-text]').textContent"

    def available(sel=bar_btn):
        page.wait_for_function(enabled, arg=sel, timeout=4000)
        return True

    def unavailable(sel=bar_btn):
        page.wait_for_function(disabled, arg=sel, timeout=4000)
        return True

    def run_update(sel=bar_btn):
        page.click(sel)
        page.click(".update-scrim [data-go]")
        page.wait_for_function(result, timeout=8000)
        text = page.evaluate(result_text)
        page.click(".update-scrim [data-dismiss]")
        return text

    # ── [test->app~views_029~1] the availability table, a connected session ──
    check("views_029 the action sits beside the ELF control, unavailable with the drive enabled", unavailable())
    page.evaluate("() => { __devmockDrive.state = 'DRIVE_STATE_DISABLED'; }")
    check("views_029 a connected session with the drive off has the action available", available())
    page.evaluate("() => { __devmockDrive.state = 'DRIVE_STATE_ENABLED'; }")
    unavailable()
    page.evaluate("() => { __devmockDrive.state = 'DRIVE_STATE_FAULTED'; }")
    check("views_029 a faulted drive has the action available", available())
    page.evaluate("() => { __devmockDrive.state = 'DRIVE_STATE_ENABLED'; }")
    unavailable()
    page.evaluate(
        "() => { __devmockDrive.mute = true; __cockpit.store.telemetry = null; __cockpit.notify('telemetry', null); }"
    )
    check("views_029 a session with no telemetry received has the action available", available())
    page.evaluate("() => { __devmockDrive.mute = false; __devmockDrive.state = 'DRIVE_STATE_DISABLED'; }")

    page.evaluate("() => { __devmockDfu.noImage = true; return __cockpit.api.loadElf('mock.elf'); }")
    check("views_029 an ELF holding no firmware image has the action unavailable", unavailable())
    page.evaluate("() => { __devmockDfu.noImage = false; return __cockpit.api.loadElf('mock.elf'); }")
    available()

    # ── [test->app~views_030~1] the dialog names the image; dismissed
    #    before the go-ahead it starts nothing ──
    page.click(bar_btn)
    named = page.evaluate("() => document.querySelector('.update-scrim [data-image]').textContent")
    check("views_030 the dialog names the image's build identity", named == "6bded7b9907a+a1b3ce2d", named)
    page.click(".update-scrim [data-dismiss]")
    page.click(bar_btn)
    page.keyboard.press("Escape")
    started = page.evaluate("() => ({ open: document.querySelector('.update-scrim') !== null, updates: __devmockDfu.updates })")
    check("views_030 dismissing before the go-ahead starts no update", started == {"open": False, "updates": 0}, started)

    # ── [test->app~views_030~1] a failed update shows its cause ──
    page.evaluate("() => { __devmockDfu.reject = 'bridge enabled'; }")
    cause = run_update()
    state = page.evaluate("() => __cockpit.store.connection.state")
    check("views_030 a refused update shows the board's cause, the session kept",
          cause == "bridge enabled" and state == "connected", (cause, state))
    page.evaluate("() => { __devmockDfu.reject = null; }")

    # ── [test->app~views_030~1] the step and the bytes of the image's size
    #    as they are reported, then the identity the device reports ──
    page.evaluate("() => { __devmockDfu.stepMs = 150; }")
    page.click(bar_btn)
    page.evaluate(
        """() => {
            window.__updateSeen = [];
            const host = document.querySelector('.update-scrim .update-progress');
            new MutationObserver(() => {
                const line = host.querySelector('[data-step]').textContent + ' | ' + host.querySelector('[data-bytes]').textContent;
                if (__updateSeen.at(-1) !== line) __updateSeen.push(line);
            }).observe(host, { childList: true, subtree: true, characterData: true });
        }"""
    )
    page.click(".update-scrim [data-go]")
    page.wait_for_function("() => window.__updateSeen.some(l => l.startsWith('Writing'))")
    mid = page.evaluate(
        "(sel) => ({ updating: __cockpit.store.updating, disabled: document.querySelector(sel).disabled,"
        " dismiss: document.querySelector('.update-scrim [data-dismiss]').hidden })",
        bar_btn,
    )
    # [test->app~views_029~1]
    check("views_029 a running update has the action unavailable",
          mid == {"updating": True, "disabled": True, "dismiss": True}, mid)
    page.wait_for_function(result, timeout=8000)
    seen = page.evaluate("() => window.__updateSeen")
    shown = page.evaluate(result_text)
    order = [next((i for i, l in enumerate(seen) if l.startswith(w)), -1) for w in ("Asking", "Opening", "Writing", "Waiting")]
    check("views_030 each step shows as it starts, in order", -1 not in order and order == sorted(order), seen)
    check("views_030 the bytes written show against the image's size",
          "Writing | 49 152 / 98 304 bytes" in seen and "Writing | 98 304 / 98 304 bytes" in seen, seen)
    check("views_030 a confirmed update shows the identity the device reports", shown == "6bded7b9907a+a1b3ce2d", shown)
    stays = page.evaluate(dialog)
    page.click(".update-scrim [data-dismiss]")
    back = page.evaluate("() => ({ open: document.querySelector('.update-scrim') !== null, state: __cockpit.store.connection.state, gate: __cockpit.store.gate })")
    check("views_030 the result shows until dismissed, the session open again",
          stays and back == {"open": False, "state": "connected", "gate": "matched"}, (stays, back))
    page.evaluate("() => { __devmockDfu.stepMs = 40; }")

    # ── [test->app~views_029~1] no session: available only with a
    #    bootloader device present ──
    page.evaluate("() => __cockpit.api.disconnect()")
    check("views_029 with no session and no bootloader device the action is unavailable", unavailable())
    page.evaluate("() => { __devmockDfu.present = true; }")
    check("views_029 a bootloader device present has the action available with no session", available())

    # ── [test->app~views_030~1] a write failure's cause; then, no port to
    #    confirm on, the image's identity ──
    page.evaluate("() => { __devmockDfu.fail = 'stall'; }")
    cause = run_update()
    check("views_030 a failed write shows its cause", cause == "write failed: stall", cause)
    page.evaluate("() => { __devmockDfu.fail = null; __devmockDfu.present = true; __cockpit.store.lastPort = null; }")
    available()
    written = run_update()
    state = page.evaluate("() => __cockpit.store.connection.state")
    check("views_030 an update with no port to confirm on shows the image's identity",
          written == "6bded7b9907a+a1b3ce2d" and state == "disconnected", (written, state))

    # ── [test->app~views_029~1] the identities differing: the action is
    #    offered on the gate, and the update brings them to agree ──
    page.evaluate("() => localStorage.clear()")
    page.goto(URL.replace("state=matched", "state=mismatch"))
    page.wait_for_function("() => window.__cockpit !== undefined")
    page.evaluate("() => __cockpit.api.loadElf('mock.elf')")
    page.wait_for_function("() => __cockpit.store.gate === 'mismatch'")
    page.evaluate("() => { __devmockDrive.state = 'DRIVE_STATE_DISABLED'; }")
    gate_btn = ".trace-gate [data-act='update-firmware']"
    check("views_029 with the identities differing the action is offered on the gate", available(gate_btn))
    reported = run_update(gate_btn)
    page.wait_for_function("() => __cockpit.store.gate === 'matched'", timeout=4000)
    check("views_030 the update from the gate confirms the ELF's identity on the board", reported == "1d77b2e4a09c", reported)


def run_budget(pw):
    """[test->app~views_015~1] the render budget, measured on the reference
    shape: 8 watched signals — 4 at the one-cycle period and 4 at 10 ms — on
    4 plots holding one of each, 30 s span, 1920x1080 css px @ DPR 1. Headed (the real GPU renders; headless
    SwiftShader is not the machine the app ships on), with the frame-rate
    limiter OFF so the run measures render capability, not the display's
    vsync — a sub-60 Hz monitor can't false-fail, and exceeding 60 means
    real headroom. 60 s when PCS_RENDER_BUDGET=full, a 12 s smoke
    otherwise — both assert the same budget rows: every 1 s window >= 60
    rendered fps, every rendered frame within 33 ms, and the trace
    renderer's draw counter advancing across the whole run (frames that
    tick while draws stall cannot pass)."""
    seconds = 60 if BUDGET_FULL else 12
    browser = pw.chromium.launch(
        headless=False,
        args=[
            "--force-device-scale-factor=1",
            "--disable-frame-rate-limit",
            "--disable-gpu-vsync",
        ],
    )
    ctx = browser.new_context(viewport={"width": 1920, "height": 1080})
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    boot(page)
    page.evaluate(
        """() => {
        const pool = __cockpit.store.signals
          .filter(s => s.kind === 'f32' && !s.readonly).map(s => s.path);
        let k = 0;
        for (let p = 0; p < 4; p++) {
          const w = __cockpit.addWidget({ type: 'plot', signals: [] });
          for (const period of [1, 200]) {
            const s = pool[k++];
            __cockpit.addWatch(s, period);
            w.addSignal(s);
          }
        }
        __cockpit.timeline.setSpan(30000);
      }"""
    )
    page.wait_for_function(
        "() => __cockpit.store.traceStatus && __cockpit.store.traceStatus.link_rate_bytes_per_s > 0",
        timeout=8000,
    )
    page.wait_for_timeout(3000)  # settle past the backfill
    min_fps, max_frame = 1e9, 0.0
    draws0 = page.evaluate("() => __cockpit.perf.snapshot().draws")
    batches0 = page.evaluate("() => window.__devmockBatches || 0")
    for _ in range(seconds):
        page.wait_for_timeout(1000)
        s = page.evaluate("() => __cockpit.perf.snapshot()")
        min_fps = min(min_fps, s["fps"])
        max_frame = max(max_frame, s["worst_ms"])
    draws = page.evaluate("() => __cockpit.perf.snapshot().draws") - draws0
    batches = page.evaluate("() => window.__devmockBatches || 0") - batches0
    # 4 plots x ~20 batches/s; 15/s of slack covers batch coalescing.
    min_draws = seconds * 15 * 4
    if BUDGET_OFF:
        print(
            f"  [skip] views_015 budget asserts (PCS_RENDER_BUDGET=off, "
            f"software-GL host) — observed min_fps={min_fps} max_frame={max_frame:.1f} "
            f"batches={batches}"
        )
        # A starved runner delivers a fraction of the nominal 20 Hz batch
        # cadence, so the floor scales to the batches the host ACTUALLY
        # emitted — "every batch drew on every plot, with coalescing
        # slack" — with an absolute minimum so a dead renderer (zero
        # draws) fails on any host.
        min_draws_off = max(20, int(batches * 4 * 0.75))
        check(
            f"views_015 renderer draws advance over {seconds} s (budget asserts off)",
            draws >= min_draws_off,
            (draws, min_draws_off, batches),
        )
    else:
        check(
            f"views_015 render budget holds over {seconds} s (min 1s fps, max frame ms, draws)",
            min_fps >= 60 and max_frame <= 33.0 and draws >= min_draws,
            (min_fps, max_frame, draws, min_draws),
        )
    check("views_015 run raised no page errors", not errors, errors[:3])
    browser.close()


def main():
    with sync_playwright() as pw:
        # The devmock streams on timers; a headless page a CI runner deems
        # hidden gets them throttled to one wake a minute and the stream
        # stalls (seen on macOS). Keep timers at full rate.
        browser = pw.chromium.launch(
            args=[
                "--disable-background-timer-throttling",
                "--disable-renderer-backgrounding",
                "--disable-backgrounding-occluded-windows",
            ],
        )
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda m: errors.append(f"console.{m.type}: {m.text}") if m.type == "error" else None)
        run(page)
        check("no page errors", not errors, errors[:3])
        browser.close()
        run_budget(pw)
    if FAILURES:
        print(f"FAILED: {len(FAILURES)}: {FAILURES}")
        sys.exit(1)
    print("all checks passed")


if __name__ == "__main__":
    main()
