"""
HITL: run the same scripted scenario on the simulator and on the PyCubed (with a fake clock that this
program drives), then compare what each one did.

    python3 hitl/run.py list
    python3 hitl/run.py sim    basic                       # simulator only (the reference)
    python3 hitl/run.py local  basic                       # the board harness on this laptop (no board needed)
    python3 hitl/run.py board  basic --port /dev/cu.usbmodem1101      # the real board only
    python3 hitl/run.py both   basic --port /dev/cu.usbmodem1101      # all of it, then compare sim vs board

Needs pyserial for the board:  pip install pyserial.
Copy hitl/hitl_board.py to the board (next to the NewCode files) first. See hitl/README.md.
"""

import argparse
import os
import sys
import time

_REAL_MONOTONIC, _REAL_SLEEP = time.monotonic, time.sleep  # sim/world.py replaces these; the serial link needs the real ones

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "sim"))
sys.path.insert(0, os.path.join(ROOT, "pycubed", "NewCode"))

# ---------------------------------------------------------------- scenarios
# Steps: ("mission_time", seconds) ("advance", seconds) ("snap",) ("state", code) ("battery", volts) ("reboot",) ("temperature", celsius)
# The final dump of every science row is added automatically.
DAY = 86400
SCENARIOS = {
    # boot, deploy, a few sweeps of science, a ground command, a brown-out. About 2 hours of fake time.
    "basic": [
        ("advance", 600),
        ("snap",),
        ("advance", 3600),
        ("snap",),
        ("state", 4),
        ("advance", 120),
        ("snap",),
        ("advance", 1800),
        ("snap",),
        ("battery", 5.9),
        ("advance", 300),
        ("snap",),
        ("battery", 8.4),
        ("advance", 600),
        ("snap",),
        ("reboot",),
        ("advance", 1200),
        ("snap",),
    ],
    # after day 14: digipeating earns science time, science spends it. About 8 hours of fake time.
    "digipeater": [
        ("advance", 4000),
        ("snap",),
        ("mission_time", 14 * DAY),
        ("advance", 3600),
        ("snap",),
        ("advance", 3 * 3600),
        ("snap",),
        ("reboot",),
        ("advance", 3600),
        ("snap",),
        ("advance", 3 * 3600),
        ("snap",),
    ],
    # only the start: boot and the burn, quick (a couple of minutes on the board)
    "short": [("advance", 300), ("snap",), ("advance", 900), ("snap",)],
}


# ---------------------------------------------------------------- a trace is what a run produced
class Trace:
    def __init__(self, name):
        self.name = name
        self.snaps = []  # dicts, in order
        self.tx = []  # (t, hex string)
        self.rows = []  # (file index, row text)
        self.events = []  # other lines from the harness
        self.min_mem_free = None
        self.mem_free = []


def parse_line(line, trace):
    """Handle one '@@...' line from the harness."""
    body = line[2:].strip()
    kind, _, rest = body.partition(" ")
    if kind == "TX":
        fields = dict(p.split("=", 1) for p in rest.split())
        trace.tx.append((float(fields["t"]), fields["hex"]))
    elif kind == "SNAP":
        fields = dict(p.split("=", 1) for p in rest.split())
        snap = {k: (float(v) if k == "t" else int(v)) for k, v in fields.items()}
        trace.mem_free.append(snap.pop("mem_free", 0))
        trace.snaps.append(snap)
    elif kind == "ROW":
        head, _, row = rest.partition(" ")
        trace.rows.append((int(head.split("=")[1]), row))
    elif kind == "ADVANCED":
        fields = dict(p.split("=", 1) for p in rest.split())
        m = int(fields.get("min_mem_free", 0))
        if m and (trace.min_mem_free is None or m < trace.min_mem_free):
            trace.min_mem_free = m
        trace.events.append(body)
    else:
        trace.events.append(body)


# ---------------------------------------------------------------- runner 1: the simulator
def run_sim(steps, dt):
    import world as W

    # World uses a virtual clock by replacing time.monotonic and time.sleep for the whole process.
    # Do that only while the simulator runs, so pyserial and the harness see the real ones.
    time.monotonic = lambda: W._clock[0]
    time.sleep = lambda s: W._clock.__setitem__(0, W._clock[0] + s)
    try:
        return _run_sim(steps, dt, W)
    finally:
        time.monotonic, time.sleep = _REAL_MONOTONIC, _REAL_SLEEP
        sys.stdout = W.console.real


def _run_sim(steps, dt, W):
    w = W.World(dt=dt)
    W.S.odmr_noise = 0.0  # the board's payload is a clean curve; make the simulator's one too
    w.fsm  # noqa: B018
    trace = Trace("sim")
    real_collect = w._collect_tx

    def collect():
        for pkt in w.radio.tx:
            trace.tx.append((round(W.now(), 1), bytes(pkt).hex()))
        real_collect()

    w._collect_tx = collect
    # The harness starts from blank NVM in IDLE, like World.__init__ does.
    for step in steps:
        op = step[0]
        if op == "advance":
            w.advance(step[1])
        elif op == "snap":
            trace.snaps.append(_sim_snap(w, W))
        elif op == "state":
            w.ground_send(step[1])
        elif op == "battery":
            W.S.battery_v = step[1]
        elif op == "temperature":
            W.S.temperature_c = step[1]
        elif op == "mission_time":
            w.fsm._clock_base = step[1]
            w.fsm._clock_started_at = w.fsm.uptime
        elif op == "reboot":
            w.reboot()
        else:
            raise ValueError(op)
    for i, name in enumerate(w.science_files()):
        with open(os.path.join(w.sd_dir, name)) as fh:
            for line in fh.read().splitlines()[1:]:
                if line.strip():
                    trace.rows.append((i, line.strip()))
    return trace


def _sim_snap(w, W):
    f = w.fsm
    return dict(
        t=round(W.now(), 1),
        state=int(f.state),
        mission_s=int(f.mission_time),
        deployed=1 if f.deployed else 0,
        sweeps=f.sweeps_completed,
        freq=f.current_sweep_freq,
        credit=int(f.science_credit),
        last_cmd=f.last_commanded,
        comms_state=w.comms.state_code,
        burns=len(W.burn_log),
        payload_err=f.payload_errors,
        task_err=f.task_error_total,
        files=len(w.science_files()),
        rows=len(w.read_rows()),
        resets=w.resets,
    )


# ---------------------------------------------------------------- runner 2/3: the board harness (here or on the board)
class LocalLink:
    """The harness on this laptop: imports hitl_board over the simulator's fake board modules."""

    def __init__(self, sd_dir=None):
        import tempfile
        import world as W

        self.W = W
        self.world = W.World(dt=1.0, sd_dir=sd_dir)  # only used to get the flight modules imported over fakes
        import hitl_board as H

        self.H = H
        H.REAL_SD = False
        H.SD_DIR = tempfile.mkdtemp(prefix="hitl_sd_")
        # the harness patches the flight modules itself; give it the fake `cubesat` they imported
        self.lines = []
        sys.stdout = _Tee(self.lines)

    def call(self, code, timeout=None):
        """Run a line like 'H.advance(600)'; return the '@@' lines it printed."""
        start = len(self.lines)
        exec(code, {"H": self.H})
        return [ln for ln in self.lines[start:]]

    def close(self):
        sys.stdout = self.W.console.real


class _Tee:
    def __init__(self, lines):
        self.lines = lines
        self.buf = ""

    def write(self, s):
        self.buf += s
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            self.lines.append(line)
        return len(s)

    def flush(self):
        pass


class SerialLink:
    """Talks to a CircuitPython board's raw REPL over USB serial."""

    def __init__(self, port, baud=115200, echo=True):
        import serial  # pyserial

        self.ser = serial.Serial(port, baud, timeout=0.2)
        self.echo = echo
        self._buf = b""
        self._enter_raw_repl()

    def _read_until(self, marker, timeout):
        """Bytes up to and including `marker`. Anything read beyond it stays buffered for the next call."""
        end = time.time() + timeout
        while True:
            i = self._buf.find(marker)
            if i >= 0:
                data, self._buf = self._buf[: i + len(marker)], self._buf[i + len(marker) :]
                return data
            if time.time() > end:
                raise TimeoutError("waiting for %r, got %r" % (marker, self._buf[-200:]))
            self._buf += self.ser.read(self.ser.in_waiting or 1)

    def _enter_raw_repl(self):
        self.ser.write(b"\r\x03\x03")  # stop whatever code.py is doing
        time.sleep(0.3)
        self.ser.reset_input_buffer()
        self._buf = b""
        self.ser.write(b"\r\x01")
        self._read_until(b"raw REPL; CTRL-B to exit\r\n>", 5)

    def call(self, code, timeout=600):
        """Run code on the board; return its printed lines. Raises RuntimeError with the traceback on an error."""
        raw = code.encode()
        for i in range(0, len(raw), 128):
            self.ser.write(raw[i : i + 128])
            time.sleep(0.01)
        self.ser.write(b"\x04")
        self._read_until(b"OK", 5)
        out = self._read_until(b"\x04", timeout)[:-1]
        err = self._read_until(b"\x04", 5)[:-1]
        self._read_until(b">", 5)
        if err:
            raise RuntimeError("board error:\n" + err.decode(errors="replace"))
        text = out.decode(errors="replace").replace("\r\n", "\n")
        lines = text.split("\n")
        if self.echo:
            for ln in lines:
                if ln.strip():
                    print("   board:", ln)
        return lines

    def close(self):
        try:
            self.ser.write(b"\x02")  # leave raw REPL
        finally:
            self.ser.close()


def run_harness(link, steps, dt, name):
    trace = Trace(name)

    def do(code, timeout=600):
        for ln in link.call(code, timeout):
            if ln.startswith("@@"):
                parse_line(ln, trace)

    do("import hitl_board as H; H.setup(%r)" % dt)
    try:
        for step in steps:
            op = step[0]
            if op == "advance":
                do("H.advance(%r)" % step[1], timeout=max(600, step[1] * 2))
            elif op == "snap":
                do("H.snap()")
            elif op == "state":
                do("H.ground_state(%d)" % step[1])
            elif op == "battery":
                do("H.set_battery(%r)" % step[1])
            elif op == "temperature":
                do("H.set_temperature(%r)" % step[1])
            elif op == "mission_time":
                do("H.set_mission_time(%r)" % step[1])
            elif op == "reboot":
                do("H.reboot()")
            else:
                raise ValueError(op)
        do("H.dump()")
    finally:
        try:
            do("H.finish()")
        except Exception as e:  # noqa: BLE001
            print("WARNING: could not restore NVM / empty /sd/hitl:", e)
    return trace


# ---------------------------------------------------------------- comparing
def _chunk(hex_):
    """('chunk', fields..., rounded points) for a sweep-chunk packet, else None."""
    import protocol

    pkt = bytes.fromhex(hex_)
    d = protocol.decode_downlink(pkt)
    if d is None:
        return None
    pts = tuple((float(c), float(p) * 1e6) for c, p in d["points"])
    return ("chunk", d["boot"], d["t0"], d["start_hz"], d["step_mhz"], d["n_points"], d["first"], pts)


def _row(text):
    out = []
    for x in text.split(","):
        try:
            out.append(float(x))
        except ValueError:
            out.append(x)
    return tuple(out)


def _same(x, y):
    """Equal, with a small tolerance on numbers: the board computes in float32, the laptop in float64."""
    if isinstance(x, (tuple, list)) and isinstance(y, (tuple, list)):
        return len(x) == len(y) and all(_same(a, b) for a, b in zip(x, y))
    if isinstance(x, float) and isinstance(y, float):
        if x != x and y != y:
            return True  # both NaN: the same missing point
        return abs(x - y) <= 1e-4 * max(1.0, abs(x), abs(y))
    return x == y


# Fields that must be identical. Everything else in a snapshot is "progress" and may differ by a little:
# the board's clock is float32, so a task due at exactly 10.0 s can land at 9.99999 and fire one tick later.
EXACT = ("state", "deployed", "last_cmd", "comms_state", "burns", "payload_err", "task_err", "files", "resets")
PROGRESS_TICKS = {"t": 2, "mission_s": 2, "freq": 2, "rows": 2, "sweeps": 0, "credit": 6}  # allowed slack, in ticks (dt)


def _tx_key(hx):
    """What a packet MUST say, ignoring the mission-time field (which follows the timing jitter)."""
    import protocol
    import tinygs_decoder

    pkt = bytes.fromhex(hx)
    d = protocol.decode_downlink(pkt)
    if d is not None:
        pts = tuple((float(c), float(p) * 1e6) for c, p in d["points"])
        return ("chunk", d["boot"], d["start_hz"], d["step_mhz"], d["n_points"], d["first"], pts)
    if len(pkt) == 20 and pkt[1] == 3:  # the status packet: drop the 4 mission-time bytes and the sweep point
        return ("status", pkt[2:9], pkt[13:16], pkt[17:])
    info = tinygs_decoder.decode(pkt)
    if info:
        return ("beacon", info["state_code"], info["battery_v"], info["temperature_c"])
    return ("other", hx)


def compare(a, b, dt=5.0):
    """
    Differences between two traces (empty list = they agree). States, counters, packet contents and the
    science values must match exactly (floats to 1e-4). Times and progress may differ by a couple of
    ticks (see EXACT / PROGRESS_TICKS). Returns a list of readable lines.
    """
    diffs = []
    if len(a.snaps) != len(b.snaps):
        diffs.append("number of snapshots: %s has %d, %s has %d" % (a.name, len(a.snaps), b.name, len(b.snaps)))
    for i, (x, y) in enumerate(zip(a.snaps, b.snaps)):
        for k in sorted(set(x) | set(y)):
            vx, vy = x.get(k), y.get(k)
            slack = PROGRESS_TICKS.get(k, 0) * dt if k not in EXACT else 0
            if abs(float(vx) - float(vy)) > slack:
                diffs.append("snapshot %d at t=%s, %s: %s=%s, %s=%s" % (i, x.get("t"), k, a.name, vx, b.name, vy))
    ta, tb = [_tx_key(h) for _t, h in a.tx], [_tx_key(h) for _t, h in b.tx]
    if abs(len(ta) - len(tb)) > 0:
        diffs.append("packets sent: %s %d, %s %d" % (a.name, len(ta), b.name, len(tb)))
    for i, (x, y) in enumerate(zip(ta, tb)):
        if not _same(x, y):
            diffs.append("packet %d differs: %s=%s ... %s=%s" % (i, a.name, str(x)[:110], b.name, str(y)[:110]))
            if len(diffs) > 30:
                break
    ra, rb = [(f, _row(r)) for f, r in a.rows], [(f, _row(r)) for f, r in b.rows]
    if abs(len(ra) - len(rb)) > 2:
        diffs.append("science rows: %s %d, %s %d" % (a.name, len(ra), b.name, len(rb)))
    for i, (x, y) in enumerate(zip(ra, rb)):
        # row = (mission_s, sweep, freq, contrast, photodiode_a, boot): the time may shift, the measurement may not
        if x[0] != y[0] or not _same(x[1][1:], y[1][1:]) or abs(x[1][0] - y[1][0]) > 3 * dt:
            diffs.append("science row %d differs: %s=%s, %s=%s" % (i, a.name, x, b.name, y))
            if len(diffs) > 40:
                break
    return diffs


def timing_note(a, b, dt=5.0):
    """How much timing jitter was tolerated (so it is visible, not hidden)."""
    n = 0
    worst = 0.0
    for x, y in zip(a.snaps, b.snaps):
        d = abs(x["t"] - y["t"])
        worst = max(worst, d)
        n += d > 0.05
    m = sum(1 for (_, p), (_, q) in zip(a.rows, b.rows) if p.split(",")[0] != q.split(",")[0])
    return "timing jitter tolerated: %d of %d snapshot clocks differ (worst %.1f s); %d of %d science rows have a different timestamp" % (
        n, len(a.snaps), worst, m, min(len(a.rows), len(b.rows)))


def report(traces, diffs=None):
    for t in traces:
        print("%-6s snapshots=%d  packets=%d  science rows=%d" % (t.name, len(t.snaps), len(t.tx), len(t.rows)))
        if t.min_mem_free is not None:
            print("       lowest free heap seen: %d bytes" % t.min_mem_free)
        if t.mem_free:
            print("       free heap at snapshots: %s" % t.mem_free)
    if diffs is not None:
        if diffs:
            print("\n%d DIFFERENCE(S):" % len(diffs))
            for d in diffs[:40]:
                print("  -", d)
        else:
            print("\nThe runs agree: same states, same packets, same science data.")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=["list", "sim", "local", "board", "both"])
    ap.add_argument("scenario", nargs="?", default="basic")
    ap.add_argument("--port")
    ap.add_argument("--dt", type=float, default=5.0, help="fake seconds per FSM step (same on both sides)")
    args = ap.parse_args()
    if args.mode == "list":
        for k, v in SCENARIOS.items():
            print(k, "-", sum(s[1] for s in v if s[0] == "advance"), "s of fake time,", len(v), "steps")
        return 0
    steps = SCENARIOS[args.scenario]
    traces = []
    if args.mode in ("sim", "both", "local"):
        traces.append(run_sim(steps, args.dt))
    if args.mode == "local":
        link = LocalLink()
        t = run_harness(link, steps, args.dt, "local")
        link.close()
        traces.append(t)
    if args.mode in ("board", "both"):
        if not args.port:
            ap.error("--port is needed (look for /dev/cu.usbmodem*)")
        link = SerialLink(args.port)
        try:
            traces.append(run_harness(link, steps, args.dt, "board"))
        finally:
            link.close()
    diffs = compare(traces[0], traces[1], args.dt) if len(traces) == 2 else None
    report(traces, diffs)
    if len(traces) == 2:
        print(timing_note(traces[0], traces[1], args.dt))
    return 1 if diffs else 0


if __name__ == "__main__":
    sys.exit(main())
