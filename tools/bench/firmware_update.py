#!/usr/bin/env python3
"""Bench check of the firmware update over USB, on the board itself.

Refuses an update with the bridge enabled, then updates the board to the
built ELF through its ROM bootloader and reads the new identity back. The
write is the desktop app's own (sw/gui/src-tauri/examples/dfu_write.rs).
Writes a dated record to docs/bench/firmware-update.md.

Run:  .venv/Scripts/python tools/bench/firmware_update.py [--port COM8]

Before the run: the motor free to turn (the bridge is enabled at zero torque
for a moment), no other program on the board's serial port, and the board
running a build other than the ELF's -- change the source and rebuild
(tools/build_arm.sh) when they agree. Windows needs the WinUSB driver on the
bootloader device (docs/setup.md).
"""

import argparse
import datetime
import itertools
import os
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
ELF = REPO / "build" / "arm-fw" / "src" / "pcs_bldc_fw.elf"
RECORD = REPO / "docs" / "bench" / "firmware-update.md"
APP = REPO / "sw" / "gui" / "src-tauri"

BOARD_VID, BOARD_PID = 0xCAFE, 0x4001
REPLY_S = 1.0
STATE_S = 2.0
SERIAL_RETURN_S = 15.0  # app~conn_006's wait for the session to re-open

sys.path.insert(0, str(REPO / "tools"))
import pcs_client  # noqa: E402  (framing + bindings)


class Link:
    """One serial session: requests answered by id, the latest telemetry kept."""

    def __init__(self, port, pb2):
        import serial
        self.pb2 = pb2
        self.ser = serial.Serial(port, 115200, timeout=0.05)
        pcs_client.grow_rx_buffer(self.ser)
        self.buffer = bytearray()
        self.ids = itertools.count(1)
        self.telemetry = None

    def close(self):
        self.ser.close()

    def pump(self):
        self.buffer += self.ser.read(4096)
        segments, self.buffer = pcs_client.split_frames(self.buffer)
        for segment in segments:
            payload = pcs_client.deframe(segment)
            if payload is None:
                continue
            env = self.pb2.Envelope()
            try:
                env.ParseFromString(payload)
            except Exception:
                continue
            if env.WhichOneof("payload") == "telemetry":
                self.telemetry = env.telemetry
            yield env

    def request(self, fill):
        env = self.pb2.Envelope(request_id=next(self.ids))
        fill(env)
        self.ser.write(pcs_client.frame(env.SerializeToString()))
        deadline = time.monotonic() + REPLY_S
        while time.monotonic() < deadline:
            for reply in self.pump():
                if reply.request_id == env.request_id and reply.WhichOneof("payload") != "telemetry":
                    return reply
        sys.exit(f"no reply to {env.WhichOneof('payload')} within {REPLY_S} s")

    def identity(self):
        return self.request(lambda env: env.identity_request.SetInParent()).identity.build_id

    def wait_state(self, state):
        self.telemetry = None
        deadline = time.monotonic() + STATE_S
        while time.monotonic() < deadline:
            for _ in self.pump():
                pass
            if self.telemetry is not None and self.telemetry.state == state:
                return True
        return False


def board_port():
    from serial.tools import list_ports
    ports = [p.device for p in list_ports.comports() if (p.vid, p.pid) == (BOARD_VID, BOARD_PID)]
    return ports[0] if len(ports) == 1 else None


def writer(mode):
    """Run the app's bench writer; its `key value` lines, or the error it ended on."""
    run = subprocess.run(
        ["cargo", "run", "--quiet", "--example", "dfu_write", "--", mode, str(ELF)],
        cwd=APP, capture_output=True, text=True,
    )
    lines = dict(line.split(" ", 1) for line in run.stdout.splitlines() if " " in line)
    error = None if run.returncode == 0 else (run.stderr.strip().splitlines() or ["writer failed"])[-1]
    return lines, error


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--port", help="the board's serial port (default: the one cafe:4001 device)")
    args = ap.parse_args()

    os.environ["PATH"] = str(Path.home() / ".cargo" / "bin") + os.pathsep + os.environ["PATH"]
    pcs_client.ensure_bindings()
    import board_pb2
    import shared_pb2 as pb2

    elf, error = writer("identity")
    if error:
        sys.exit(f"{ELF}: {error}")
    port = args.port or board_port()
    if port is None:
        sys.exit("the board's serial port is not the one cafe:4001 device; name it with --port")

    link = Link(port, pb2)
    before = link.identity()
    if before == elf["identity"]:
        sys.exit(f"the board already runs the ELF's build {before}: change the source and rebuild")
    if not link.wait_state(board_pb2.DRIVE_STATE_DISABLED):
        sys.exit("the drive is not off: stop it, or clear its fault, and run again")
    checks = []

    def enter():
        return link.request(lambda env: env.enter_bootloader_request.SetInParent()).response

    def run_command(fill):
        def build(env):
            env.board_request.run.mode = board_pb2.MODE_FOC_TORQUE
            fill(env.board_request.run.setpoints.add(t_us=0))
        return link.request(build).response

    # [test->sys~conn_005~1] with the bridge enabled the update is refused
    # and the reported identity is unchanged.
    started = run_command(lambda sp: setattr(sp, "torque_nm", 0.0))
    enabled = started.accepted and link.wait_state(board_pb2.DRIVE_STATE_ENABLED)
    refusal = enter() if enabled else None
    run_command(lambda sp: sp.stop.SetInParent())
    stopped = link.wait_state(board_pb2.DRIVE_STATE_DISABLED)
    if not (enabled and stopped):
        link.close()
        sys.exit(f"could not enable then stop the bridge (start: {started.cause or 'accepted'})")
    checks.append(("with the bridge enabled the entry request is refused",
                   not refusal.accepted, f"cause `{refusal.cause}`" if not refusal.accepted else "accepted"))
    after_refusal = link.identity()
    checks.append(("the identity is unchanged by the refused update", after_refusal == before, f"`{after_refusal}`"))

    # [test->fw~hal_bootloader_002~1] after an entry request the ROM
    # bootloader is running: the device answers as 0483:DF11.
    entry = enter()
    link.close()
    if not entry.accepted:
        sys.exit(f"entry request refused with the drive off: {entry.cause}")
    wrote, error = writer("write")
    checks.append(("after the entry request the device answers on USB as `0483:DF11`",
                   "bootloader" in wrote, f"opened after {wrote['bootloader']} ms" if "bootloader" in wrote else error))
    checks.append(("the image is written and the bootloader leaves USB",
                   error is None and wrote.get("written") == elf["image"],
                   f"{wrote.get('written', 0)} of {elf['image']} bytes" + (f", {error}" if error else "")))

    # [test->fw~hal_bootloader_003~1] after the ROM bootloader writes an
    # image and leaves, the device answers as the firmware's serial device.
    # [test->fw~hal_bootloader_002~1] the reset that start makes runs the
    # firmware, not the bootloader again.
    # [test->sys~conn_005~1] the update completes with the new build's
    # identity confirmed.
    after = None
    left = time.monotonic()
    while after is None and (time.monotonic() - left) < SERIAL_RETURN_S:
        try:
            link = Link(port, pb2)
            after = link.identity()
            link.close()
        except Exception:  # the port not back, or not open yet
            time.sleep(0.25)
    returned = time.monotonic() - left
    checks.append(("after the write the device answers as the firmware's serial device",
                   after is not None, f"after {returned:.1f} s" if after is not None else f"not within {SERIAL_RETURN_S:.0f} s"))
    checks.append(("the device reports the written build's identity",
                   after == elf["identity"], f"`{after}`, from `{before}`"))

    passed = all(ok for _, ok, _ in checks)
    for name, ok, detail in checks:
        print(f"  [{'ok' if ok else 'FAIL'}] {name}: {detail}")
    rows = "\n".join(f"| {name} | {detail} | {'pass' if ok else '**fail**'} |" for name, ok, detail in checks)
    RECORD.write_text(
        "# Bench record: firmware update over USB\n\n"
        "Written by `tools/bench/firmware_update.py`; each run replaces it.\n\n"
        f"- Date: {datetime.date.today().isoformat()}\n"
        f"- Firmware identity: `{elf['identity']}`, written over `{before}`\n"
        f"- Image: {elf['image']} bytes\n"
        f"- Result: **{'pass' if passed else 'fail'}**\n\n"
        "| Check | Measured | Result |\n|---|---|---|\n" + rows + "\n",
        encoding="utf-8", newline="\n",
    )
    print(f"record: {RECORD.relative_to(REPO)}")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
