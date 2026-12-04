"""
Tests for the HITL tooling itself (no board needed):
  - the board harness, run on this laptop, behaves exactly like the simulator for the scenarios
  - compare() really notices a difference
  - the serial link speaks the raw-REPL protocol correctly (tested against an emulated board over a pty)
Run:  python3 hitl/test_hitl.py     (the serial test needs pyserial and is skipped without it)
"""

import copy
import io
import os
import sys
import threading
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import run  # noqa: E402

REAL_OUT = sys.__stdout__


def _say(*a):
    print(*a, file=REAL_OUT)


def _local(steps, dt=5.0):
    sim = run.run_sim(steps, dt)
    link = run.LocalLink()
    try:
        loc = run.run_harness(link, steps, dt, "local")
    finally:
        link.close()
    return sim, loc


def test_harness_matches_the_simulator_on_every_scenario():
    for name in ("short", "basic", "digipeater"):
        sim, loc = _local(run.SCENARIOS[name])
        assert len(sim.snaps) >= 2 and len(sim.tx) > 0
        diffs = run.compare(sim, loc)
        assert not diffs, (name, diffs[:5])


def test_the_digipeater_scenario_really_switches_states():
    sim, _ = _local(run.SCENARIOS["digipeater"])
    assert {s["state"] for s in sim.snaps} >= {4}
    assert max(s["sweeps"] for s in sim.snaps) >= 1


def test_compare_notices_changes():
    sim, loc = _local(run.SCENARIOS["basic"])
    assert run.compare(sim, loc) == []
    t = copy.deepcopy(loc)
    t.snaps[2]["state"] = 1
    assert any("state" in d for d in run.compare(sim, t))
    t = copy.deepcopy(loc)
    t.tx[5] = (t.tx[5][0], t.tx[5][1][:-2] + "00")  # one wrong byte in one packet
    assert run.compare(sim, t)
    t = copy.deepcopy(loc)
    del t.tx[-1]
    assert any("packets sent" in d for d in run.compare(sim, t))
    t = copy.deepcopy(loc)
    f, row = t.rows[10]
    parts = row.split(",")
    parts[3] = "0.5"  # a contrast value that is not the one measured
    t.rows[10] = (f, ",".join(parts))
    assert any("science row" in d for d in run.compare(sim, t))
    t = copy.deepcopy(loc)
    t.snaps[-1]["credit"] += 100
    assert any("credit" in d for d in run.compare(sim, t))


def test_a_run_never_touches_the_real_nvm():
    """The flight modules get a RAM stand-in during the run; the real NVM keeps its bytes AND its identity."""
    import world as W

    link = run.LocalLink()
    try:
        Q, C = W.sys.modules["QubeSatFSM"], W.sys.modules["Comms"]
        real_q, real_c = Q._nvm, C._nvm
        for i in range(len(real_q)):
            real_q[i] = (i * 7 + 3) & 0xFF  # recognisable bytes standing in for the board's real state
        before = bytes(real_q)
        run.run_harness(link, run.SCENARIOS["basic"], 5.0, "local")
        assert Q._nvm is real_q and C._nvm is real_c, "the real NVM objects are put back"
        assert bytes(real_q) == before, "and nothing was written to them"
    finally:
        link.close()


def test_a_tick_of_timing_jitter_is_tolerated_but_not_more():
    sim, loc = _local(run.SCENARIOS["basic"])
    t = copy.deepcopy(loc)
    t.snaps[1]["t"] += 5.0  # one tick late: float32 clock on the board
    t.snaps[1]["mission_s"] += 5
    f, row = t.rows[40]
    parts = row.split(",")
    parts[0] = str(float(parts[0]) + 5.0)
    t.rows[40] = (f, ",".join(parts))
    assert run.compare(sim, t) == []
    t.snaps[1]["t"] += 40.0  # a clock that is far off is a real difference
    assert any(", t:" in d for d in run.compare(sim, t))
    t = copy.deepcopy(loc)
    f, row = t.rows[40]
    parts = row.split(",")
    parts[0] = str(float(parts[0]) + 60.0)  # a row stamped a minute late
    t.rows[40] = (f, ",".join(parts))
    assert any("science row" in d for d in run.compare(sim, t))


def test_a_different_clock_step_is_noticed():
    """Same scenario, different fake-clock step: the runs are NOT the same, and compare says so."""
    a = run.run_sim(run.SCENARIOS["short"], 5.0)
    b = run.run_sim(run.SCENARIOS["short"], 10.0)
    assert run.compare(a, b)


# ---------------------------------------------------------------- serial link against an emulated board
class _EmulatedBoard(threading.Thread):
    """Speaks MicroPython's raw REPL on a pty and runs the harness for real."""

    def __init__(self, master):
        super().__init__(daemon=True)
        self.master = master
        self.ns = {}
        self.stop = False

    def run(self):
        buf = b""
        while not self.stop:
            try:
                chunk = os.read(self.master, 4096)
            except OSError:
                return
            if not chunk:
                continue
            buf += chunk
            while True:
                if buf.startswith(b"\r\x03\x03"):
                    buf = buf[3:]
                    continue
                if buf.startswith(b"\r\x01"):
                    buf = buf[2:]
                    os.write(self.master, b"raw REPL; CTRL-B to exit\r\n>")
                    continue
                if buf.startswith(b"\x02"):
                    buf = buf[1:]
                    continue
                if b"\x04" in buf:
                    code, _, buf = buf.partition(b"\x04")
                    os.write(self.master, b"OK" + self._exec(code.decode()) + b"\x04\x04>")
                    continue
                break

    def _exec(self, code):
        out = io.StringIO()
        old = sys.stdout
        sys.stdout = out
        err = ""
        try:
            exec(code, self.ns)
        except BaseException:  # noqa: BLE001
            err = traceback.format_exc()
        finally:
            sys.stdout = old
        text = out.getvalue().replace("\n", "\r\n").encode()
        return text + (b"\x04" + err.encode() if err else b"")


def test_serial_link_runs_the_harness_over_a_raw_repl():
    try:
        import serial  # noqa: F401
    except ImportError:
        _say("      (skipped: pyserial is not installed)")
        return
    import tempfile

    import world as W

    steps = run.SCENARIOS["short"]
    sim = run.run_sim(steps, 5.0)
    W.World(dt=1.0)  # gets the flight modules imported over fake board modules, as LocalLink does
    import hitl_board as H

    H.REAL_SD = False
    H.SD_DIR = tempfile.mkdtemp(prefix="hitl_sd_")
    master, slave = os.openpty()
    board = _EmulatedBoard(master)
    board.start()
    link = None
    try:
        link = run.SerialLink(os.ttyname(slave), echo=False)
        try:
            link.call("raise ValueError('boom')")
            assert False, "an error on the board must be reported"
        except RuntimeError as e:
            assert "boom" in str(e)
        tr = run.run_harness(link, steps, 5.0, "board")
    finally:
        board.stop = True
        if link:
            link.close()
        sys.stdout = REAL_OUT
    diffs = run.compare(sim, tr)
    assert not diffs, diffs[:5]


if __name__ == "__main__":
    tests = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_")]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            _say("PASS", name)
        except Exception as e:  # noqa: BLE001
            failed += 1
            _say("FAIL", name, "->", repr(e))
            traceback.print_exc(file=REAL_OUT)
        finally:
            sys.stdout = REAL_OUT
    _say("%d/%d passed" % (len(tests) - failed, len(tests)))
    sys.exit(1 if failed else 0)
