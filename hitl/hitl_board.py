"""
hitl_board.py: the board side of the hardware-in-the-loop test. Copy it to the PyCubed next to the
NewCode files. The host (hitl/run.py) calls the functions below over the USB serial REPL.

WHAT IS REAL: the flight code itself (QubeSatFSM, Comms, Task, protocol, PayloadUART's import), the
CircuitPython interpreter, its heap, the SD card (a folder of its own, /sd/hitl), float32 maths.

WHAT IS FAKE, so that two runs of the same scenario can be compared exactly:
  the clock (the host decides how fast time goes; days pass in minutes), the burn wire (nothing is
  ever energised), the payload (a clean ODMR curve with fixed latencies), the radio (an in-memory
  list: what the FSM "sends" is recorded, what the ground "sends" is injected), the battery and
  temperature (set by the host).

WHAT IT TOUCHES: the folder /sd/hitl (emptied at setup(), emptied again by finish()). Nothing else on the
SD card is read or changed. The NVM is NOT touched: while a run is going, the flight modules keep their
"NVM" in an ordinary RAM bytearray instead (the same 256 bytes layout), so the real NVM, with the deploy
flag, the mission clock and the radio state, is never read or written.

Output to the host is plain lines starting with "@@" (key=value pairs): no json, no f-strings
inside f-strings, so it runs on CircuitPython 8.2.10. It also runs on a laptop (see test_hitl.py).
"""

import gc
import math
import os
import sys
import time as _real_time

try:
    from binascii import hexlify
except ImportError:  # not expected on CircuitPython
    hexlify = None

REAL_SD = True  # False on a laptop: there is no board library, so files are made by the harness itself
SD_DIR = "/sd/hitl"  # the harness's private folder; the test on a laptop points this somewhere else
DT = 5.0  # seconds of fake time per FSM step (the host can change it with setup())

# ---------------------------------------------------------------- the fake clock
_clk = [0.0]


class _TimeShim:
    """Stands in for the `time` module inside the flight modules (they only use these)."""

    def monotonic(self):
        return _clk[0]

    def time(self):
        return _clk[0]

    def sleep(self, seconds):
        _clk[0] += seconds


_shim = _TimeShim()

# ---------------------------------------------------------------- fake hardware
BATTERY_V = [8.2]
TEMPERATURE_C = [25.0]
CONTRAST_LATENCY_S = 1.0  # same numbers as the simulator (measured on the board)
PHOTODIODE_LATENCY_S = 0.4


def odmr_contrast(freq):
    """Clean synthetic ODMR curve, no noise, so two runs agree: two dips around 2870 MHz."""
    lo = 2870.0 - 7.0
    hi = 2870.0 + 7.0
    w2 = 25.0
    dip = 0.12 * (w2 / ((freq - lo) ** 2 + w2) + w2 / ((freq - hi) ** 2 + w2))
    return 1.0 - dip


class FakePayload:
    def ping(self):
        return True

    def read_photodiode(self):
        _clk[0] += PHOTODIODE_LATENCY_S
        return 1.5e-6

    def measure_contrast(self, freq, timeout=30.0):
        _clk[0] += CONTRAST_LATENCY_S
        return odmr_contrast(freq)


class DryBurn:
    calls = []

    def setup(self):
        pass

    def cubesatBurn(self, burn_num, dutycycle, duration):
        DryBurn.calls.append((_clk[0], burn_num))
        _clk[0] += duration  # the real driver sleeps for the burn time
        return True

    def burningCheck(self):
        return "dry (HITL)"


class FakeRadio:
    def __init__(self):
        self.rx = []
        self.tx = []

    def receive(self, timeout=0, with_header=False):
        return self.rx.pop(0) if self.rx else None

    def send(self, b, destination=None, node=None, identifier=None, flags=None, **kw):
        self.tx.append(bytes([destination or 0, node or 0, identifier or 0, flags or 0]) + bytes(b))

    def sleep(self):
        pass

    def idle(self):
        pass

    def _write_u8(self, address, value):
        pass


class FakeDualRadio:
    """Replaces DualModeRadio (its register-level behaviour has its own tests)."""

    def __init__(self, radio):
        self.radio = radio
        self.modulation = 0

    def set_modulation(self, modulation):
        self.modulation = modulation

    def send_packet(self, packet):
        self.radio.tx.append(bytes(packet))
        return True

    def receive_packet(self, timeout=0.1):
        return self.radio.rx.pop(0) if self.radio.rx else None


class _Micro:
    class RunMode:
        NORMAL = 0

    def on_next_reset(self, mode):
        pass

    def reset(self):
        raise _Reset()


class _Reset(BaseException):
    """A hard reset requested by the flight code; advance() turns it into a reboot."""


class _Cubesat:
    """What the flight code sees as `cubesat`: scripted battery/temperature, the real SD card."""

    hardware = {"Radio1": True}
    c_state_err = 0
    c_boot = 1

    def __init__(self, real):
        self._real = real
        self.micro = _Micro()

    @property
    def battery_voltage(self):
        return BATTERY_V[0]

    @property
    def temperature(self):
        return TEMPERATURE_C[0]

    @property
    def solar_charging(self):
        return True

    def charge_current(self):
        return 120.0

    def new_file(self, substring, binary=False):
        # the flight code asks for /data/mission...; keep everything in the harness's own folder
        name = substring.replace("/data/", "/hitl/", 1)
        if self._real is not None:
            return self._real.new_file(name, binary=binary)
        if not _exists(SD_DIR):
            os.mkdir(SD_DIR)
        n = 0
        while _exists("%s/mission%05d.txt" % (SD_DIR, n)):
            n += 1
        path = "%s/mission%05d.txt" % (SD_DIR, n)
        with open(path, "a"):
            pass
        return path

    def log(self, msg):
        pass


def _exists(path):
    try:
        os.stat(path)
        return True
    except OSError:
        return False


# ---------------------------------------------------------------- state of the harness
_s = {}  # fsm, comms, radio, modules, saved NVM
_tx_seen = [0]


def _science_files():
    if not _exists(SD_DIR):
        return []
    return sorted(n for n in os.listdir(SD_DIR) if n.startswith("mission"))


def _empty_dir():
    if not _exists(SD_DIR):
        try:
            os.mkdir(SD_DIR)
        except OSError:
            pass
        return
    for n in os.listdir(SD_DIR):
        os.remove(SD_DIR + "/" + n)


def _out(text):
    print("@@" + text)


def _install():
    """Import the flight modules, put the fakes into them, and return (Comms, QubeSatFSM, StateCodeGenerator)."""
    import Comms
    import QubeSatFSM
    import Task
    import StateCodeGenerator

    # remember what was there so finish() can put it back (and a later run in the same process starts clean)
    orig = []  # (module or class, name, value); a list, because CircuitPython modules cannot be dict keys
    for mod, name in (
        (Task, "time"),
        (QubeSatFSM, "time"),
        (Comms, "time"),
        (QubeSatFSM, "BurnWire"),
        (QubeSatFSM, "PayloadUART"),
        (Comms, "DualModeRadio"),
        (QubeSatFSM, "cubesat"),
        (Comms, "cubesat"),
    ):
        orig.append((mod, name, getattr(mod, name, None)))
    orig.append((QubeSatFSM.QubeSatFSM, "SCIENCE_DIR", QubeSatFSM.QubeSatFSM.SCIENCE_DIR))
    orig.append((QubeSatFSM, "_nvm", QubeSatFSM._nvm))
    orig.append((Comms, "_nvm", Comms._nvm))
    # RAM stand-in for the NVM. One shared array, like the real one (both modules use the same chip).
    ram_nvm = bytearray(len(QubeSatFSM._nvm))
    QubeSatFSM._nvm = ram_nvm
    Comms._nvm = ram_nvm
    _s["orig"] = orig
    Task.time = _shim
    QubeSatFSM.time = _shim
    Comms.time = _shim
    QubeSatFSM.BurnWire = DryBurn
    QubeSatFSM.PayloadUART = lambda *a: FakePayload()
    Comms.DualModeRadio = FakeDualRadio
    real = getattr(QubeSatFSM, "cubesat", None) if REAL_SD else None
    fake = _Cubesat(real)
    QubeSatFSM.cubesat = fake
    Comms.cubesat = fake
    QubeSatFSM.QubeSatFSM.SCIENCE_DIR = SD_DIR
    return Comms, QubeSatFSM, StateCodeGenerator


def _boot(clear_nvm):
    C, Q, SC = _s["C"], _s["Q"], _s["SC"]
    if clear_nvm:
        nvm = Q._nvm  # the RAM stand-in, never the real chip
        for i in range(len(nvm)):
            nvm[i] = 0
    if clear_nvm:
        DryBurn.calls = []  # like the simulator, a reboot does not forget burns that already happened
    _s["radio"] = FakeRadio()
    _s["fsm"] = Q.QubeSatFSM()
    _s["comms"] = C.CommsManager(_s["radio"])
    if clear_nvm:
        _s["comms"].state_code = SC.StateID.IDLE  # blank NVM would read as STOP (silent)
    _s["fsm"].attach_comms(_s["comms"])
    _s["radio"].rx = []
    _tx_seen[0] = 0


def setup(dt=5.0):
    """Start a fresh run from blank NVM and an empty /sd/hitl. Call once, first."""
    global DT
    DT = dt
    gc.collect()
    C, Q, SC = _install()
    _s["C"], _s["Q"], _s["SC"] = C, Q, SC
    _clk[0] = 0.0
    BATTERY_V[0] = 8.2
    TEMPERATURE_C[0] = 25.0
    _empty_dir()
    _s["resets"] = 0
    _boot(clear_nvm=True)
    _out("READY dt=%s mem_free=%d" % (dt, _mem()))


def finish():
    """Empty /sd/hitl and take the fakes (and the RAM NVM) out of the flight modules again."""
    for mod, name, value in _s.get("orig", []):
        setattr(mod, name, value)
    _s["orig"] = []
    _empty_dir()
    _out("FINISHED")


def _mem():
    try:
        gc.collect()
        return gc.mem_free()
    except Exception:
        return 0


def _hex(b):
    if hexlify is not None:
        return hexlify(bytes(b)).decode()
    return "".join("%02x" % x for x in bytes(b))


def _flush_tx():
    tx = _s["radio"].tx
    for pkt in tx:
        _out("TX t=%.1f hex=%s" % (_clk[0], _hex(pkt)))
    del tx[:]


def advance(seconds):
    """Run the FSM for `seconds` of fake time, DT per step. Packets it sends are reported as they appear."""
    end = _clk[0] + seconds
    min_free = 1 << 30
    steps = 0
    while _clk[0] < end:
        _clk[0] += DT
        try:
            try:
                _s["fsm"].tick(_clk[0])
            except _Reset:
                raise
            except Exception as e:  # the same handler as QubeSatFSM.run(): count, wait 10 s, hard reset
                print("[FSM] FATAL ERROR:", e)
                _s["fsm"].crash_streak += 1
                _s["Q"]._save_streak(_s["fsm"].crash_streak)
                _clk[0] += 10
                raise _Reset()
        except _Reset:
            reboot()
        _flush_tx()
        steps += 1
        if steps % 200 == 0:  # looking at the heap costs a collection; once in a while is enough
            min_free = min(min_free, _mem())
    _out("ADVANCED t=%.1f steps=%d min_mem_free=%d" % (_clk[0], steps, min_free if min_free < (1 << 30) else _mem()))


def reboot():
    _s["resets"] += 1
    _boot(clear_nvm=False)
    _out("REBOOT n=%d t=%.1f" % (_s["resets"], _clk[0]))


def ground_state(code):
    """The ground sends a state command. Built by the flight code's own builder (AES on the board)."""
    _s["radio"].rx.append(_s["C"].build_state_command(code))
    _out("GROUND state=%d t=%.1f" % (code, _clk[0]))


def set_battery(volts):
    BATTERY_V[0] = volts
    _out("BATTERY v=%s" % volts)


def set_mission_time(seconds):
    """Jump the mission clock (for example to day 14). Same two lines the FSM tests use."""
    f = _s["fsm"]
    f._clock_base = seconds
    f._clock_started_at = f.uptime
    _out("MISSION_TIME s=%d" % seconds)


def set_temperature(celsius):
    TEMPERATURE_C[0] = celsius
    _out("TEMPERATURE c=%s" % celsius)


def _rows():
    rows = 0
    for n in _science_files():
        with open(SD_DIR + "/" + n) as f:
            f.readline()
            for line in f:
                if line.strip():
                    rows += 1
    return rows


def snap():
    """One line of the FSM's observable state."""
    f, C, SC = _s["fsm"], _s["C"], _s["SC"]
    _out(
        "SNAP t=%.1f state=%d mission_s=%d deployed=%d sweeps=%d freq=%d credit=%d last_cmd=%d comms_state=%d "
        "burns=%d payload_err=%d task_err=%d files=%d rows=%d resets=%d mem_free=%d"
        % (
            _clk[0],
            f.state,
            int(f.mission_time),
            1 if f.deployed else 0,
            f.sweeps_completed,
            f.current_sweep_freq,
            int(f.science_credit),
            f.last_commanded,
            _s["comms"].state_code,
            len(DryBurn.calls),
            f.payload_errors,
            f.task_error_total,
            len(_science_files()),
            _rows(),
            _s["resets"],
            _mem(),
        )
    )


def dump():
    """Every science row, as the host will compare them: file index, then the comma-separated row."""
    for i, n in enumerate(_science_files()):
        with open(SD_DIR + "/" + n) as f:
            f.readline()
            for line in f:
                if line.strip():
                    _out("ROW file=%d %s" % (i, line.strip()))
    _out("DUMPED")
