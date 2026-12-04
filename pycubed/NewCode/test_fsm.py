"""
Desktop tests for the FSM, Task scheduler and Comms command path.

Run from this directory:   python3 test_fsm.py
No hardware needed. `pycubed`, `BurnWire` and `PayloadUART` are stubbed, and the clock is
faked. The stub `cubesat` only has attributes that exist in the board's pycubed.py
(checked against pc-backup/lib/pycubed.py), so if the FSM touches one that doesn't exist
it fails here instead of being silently swallowed by a try/except on the board.
"""

import contextlib
import io
import os
import struct
import sys
import tempfile
import time
import types

sys.path.insert(0, ".")

# ---- fake clock (Task, Comms and the FSM all call time.monotonic / time.sleep) ----
clock = [0.0]
time.monotonic = lambda: clock[0]


class StopRun(
    BaseException
):  # BaseException so run()'s `except Exception` doesn't eat it
    pass


# ---- stubs ----
class CubeSat:
    """Only what the real board library provides."""

    battery_voltage = 8.2  # V
    temperature = 25.0  # degC (IMU)
    solar_charging = True

    def charge_current(
        self,
    ):  # a plain method on the real board (no @property), so a test must call it
        return 120.0  # mA

    c_state_err = 0
    c_boot = 1
    hardware = {"Radio1": True}
    sd_ok = True

    sd_dir = tempfile.mkdtemp()
    n_files = 0

    def new_file(self, substring, binary=False):
        if not self.sd_ok:
            return None
        CubeSat.n_files += 1
        return os.path.join(CubeSat.sd_dir, "mission%05d.txt" % CubeSat.n_files)

    def log(self, msg):
        pass

    class micro:
        class RunMode:
            NORMAL = 0

        resets = []

        @staticmethod
        def on_next_reset(mode):
            pass

        @staticmethod
        def reset():
            CubeSat.micro.resets.append(clock[0])
            raise StopRun()  # end the loop under test; a real reset never returns


cubesat = CubeSat()
pycubed = types.ModuleType("pycubed")
pycubed.cubesat = cubesat
sys.modules["pycubed"] = pycubed
# The FSM and BurnWire import `lib.pycubed`, Comms and PayloadUART import `pycubed`. Stub both
# names to the same object here. (On the board that mix could load the library twice: Q-X5.)
_lib = types.ModuleType("lib")
_lib.__path__ = []
_lib.pycubed = pycubed
sys.modules["lib"] = _lib
sys.modules["lib.pycubed"] = pycubed

burns = []  # time of every wire burn
burn_wires = []  # which wire each burn used
burn_mode = {"fail": False, "fail_wire": None}


class FakeBurnWire:
    """Same contract as BurnWire.py: setup() before every burn, False (not an exception) if not ready."""

    def __init__(self, *a):
        self.ready = False

    def setup(self):
        self.ready = True

    def cubesatBurn(self, num, duty, dur):
        if duty == 0 or dur == 0:
            return True
        if not self.ready:
            return False
        if burn_mode["fail"] or burn_mode["fail_wire"] == num:
            raise RuntimeError("relay fail")
        burns.append(clock[0])
        burn_wires.append(num)
        self.ready = False  # the real driver clears it after each burn
        return True

    def burningCheck(self):
        return "not burning"


m = types.ModuleType("BurnWire")
m.BurnWire = FakeBurnWire
sys.modules["BurnWire"] = m
payload_mode = {"fail": False}


class FakePayload:
    def ping(self):
        return not payload_mode["fail"]

    def read_photodiode(self):
        return None if payload_mode["fail"] else 1.5e-6

    def measure_contrast(self, freq, timeout=30.0):
        return None if payload_mode["fail"] else 0.01 * (freq - 2790)


m = types.ModuleType("PayloadUART")
m.PayloadUART = lambda *a: FakePayload()
sys.modules["PayloadUART"] = m

# Comms drives the radio through DualModeRadio (FSK uplink, LoRa downlink). The real adapter
# needs SX127x register access and is tested on its own in test_dual_mode_radio.py; here FSK
# frames simply come from radio.rx, so these tests cover the FSM <-> Comms interface.
_dm = types.ModuleType("DualModeRadio")
_dm.LORA, _dm.FSK, _dm.MAX_FSK_PACKET = 0, 1, 63


class _StubDualModeRadio:
    def __init__(self, radio):
        self.radio = radio
        self.modulation = _dm.LORA

    def set_modulation(self, modulation):
        self.modulation = modulation

    def send_packet(self, packet):
        self.radio.tx.append(bytes(packet))
        return True

    def receive_packet(self, timeout=0.1):
        if self.radio.fail:
            raise RuntimeError("spi hang")
        return self.radio.rx.pop(0) if self.radio.rx else None


_dm.DualModeRadio = _StubDualModeRadio
sys.modules["DualModeRadio"] = _dm

import Comms as C  # noqa: E402
import protocol as PR  # noqa: E402
import QubeSatFSM as Q  # noqa: E402
from StateCodeGenerator import StateID  # noqa: E402
from Task import Task  # noqa: E402


class Radio:
    def __init__(self):
        self.rx, self.tx = [], []
        self.fail = False

    def receive(self, timeout=0, with_header=False):
        if self.fail:
            raise RuntimeError("spi hang")
        return self.rx.pop(0) if self.rx else None

    def send(self, b, destination=None, node=None, identifier=None, flags=None, **kw):
        """pycubed_rfm9x.send(): the RadioHead header goes in front. send_raw() feeds the first
        4 bytes of our packet in as that header, so tx holds exactly the bytes on air.
        """
        if self.fail:
            raise RuntimeError("spi hang")
        header = bytes([destination or 0, node or 0, identifier or 0, flags or 0])
        self.tx.append(header + bytes(b))

    # what configure_radio() calls on the chip
    regs = None

    def sleep(self):
        pass

    def idle(self):
        pass

    def _write_u8(self, address, value):
        if self.regs is None:
            self.regs = {}
        self.regs[address] = value


def reset_world():
    clock[0] = 0.0
    cubesat.battery_voltage = 8.2
    cubesat.temperature = 25.0
    cubesat.sd_ok = True
    for name in os.listdir(CubeSat.sd_dir):
        os.remove(os.path.join(CubeSat.sd_dir, name))
    CubeSat.n_files = 0
    burns.clear()
    burn_wires.clear()
    burn_mode["fail"] = False
    burn_mode["fail_wire"] = None
    payload_mode["fail"] = False
    CubeSat.micro.resets.clear()
    cubesat.c_state_err = 0
    for i in range(len(Q._nvm)):
        Q._nvm[i] = 0
    for i in range(len(C._nvm)):
        C._nvm[i] = 0


def make(comms=True):
    reset_world()
    with contextlib.redirect_stdout(io.StringIO()):
        f = Q.QubeSatFSM()
        radio = Radio()
        if comms:
            cm = C.CommsManager(radio)
            cm.state_code = StateID.IDLE
            f.attach_comms(cm)
        else:
            cm = None
    return f, cm, radio


def step(f, cm, dt, n=1):
    """One FSM loop iteration per step (same logic as run(), minus the sleep)."""
    with contextlib.redirect_stdout(io.StringIO()):
        for _ in range(n):
            clock[0] += dt
            f.tick(clock[0])  # the same loop body run() uses


def cmd(radio, code):
    radio.rx.append(C.build_state_command(code))


# ---------------------------------------------------------------- tests
def test_state_codes_match_comms():
    assert StateID.STOP == C.STATE_STOP
    assert StateID.IDLE == C.STATE_IDLE
    assert StateID.DEPLOY == C.STATE_DEPLOY
    assert StateID.SCIENCE == C.STATE_SCIENCE
    assert StateID.COMMS == C.STATE_COMMS


def test_radio_frequency_is_the_team_answer():
    assert abs(C.FREQ_MHZ - 437.42) < 1e-9


def test_task_scheduling():
    ran = []
    now_task = Task("now", 1, 10, False, lambda: ran.append("now"))
    later = Task("later", 2, 10, True, lambda: ran.append("later"))
    once = Task("once", 3, None, False, lambda: ran.append("once"))
    delayed = Task("delayed", 4, None, False, lambda: ran.append("delayed"), delay=100)
    assert now_task.is_due(0) and not later.is_due(0) and once.is_due(0)
    assert not delayed.is_due(0) and not delayed.is_due(99) and delayed.is_due(100)
    assert later.is_due(10)
    once.run()
    assert once.done and not once.is_due(1e9)  # one-shot never reruns


def test_boot_idle_then_deploy_then_science():
    f, cm, radio = make()
    assert f.state == StateID.IDLE
    step(f, cm, 10, 300)  # 3000 s: still idle
    assert f.state == StateID.IDLE and not burns
    step(f, cm, 10, 70)  # past 3600 s
    assert burns, "burn wire should fire after DEPLOY_AFTER_IDLE_S"
    assert f.deployed and Q._nvm[Q._NVM_DEPLOYED] == Q._DEPLOYED_MAGIC
    step(f, cm, 10, 5)
    assert f.state == StateID.SCIENCE, "first 14 days after the burn are all science"


def test_reboot_does_not_reburn():
    f, cm, radio = make()
    step(f, cm, 10, 380)
    n = len(burns)
    assert n >= 1
    clock[0] = 0.0
    with contextlib.redirect_stdout(io.StringIO()):
        f2 = Q.QubeSatFSM()  # fresh object, same NVM
    assert f2.deployed
    f2.state = StateID.IDLE
    step(f2, None, 10, 500)
    assert len(burns) == n  # deployed flag survived; no deploy path


def test_low_battery_forces_idle_from_science():
    f, cm, radio = make()
    step(f, cm, 10, 380)
    assert f.state != StateID.IDLE
    cubesat.battery_voltage = 5.9
    step(f, cm, 30, 3)
    assert f.state == StateID.IDLE




def test_a_ground_state_command_does_not_hold_the_state():
    """No lock: the FSM's own transition check undoes a commanded state it does not agree with."""
    f, cm, radio = make()
    step(f, cm, 10, 380)
    assert f.state == StateID.SCIENCE
    cmd(radio, StateID.COMMS)
    step(f, cm, 1, 2)
    assert f.state == StateID.COMMS
    step(f, cm, 10, 400)
    assert f.state == StateID.SCIENCE, "the schedule says science for the first 14 days"


def test_comms_state_confirms_solar_and_flags_no_charge():
    """The FSM swallows hardware errors in try/except, so assert the *outcome*."""
    f, cm, radio = make()
    cmd(radio, StateID.COMMS)
    step(f, cm, 1, 3)
    assert f.state == StateID.COMMS
    step(f, cm, 1, 5)  # solar task is immediate in COMMS
    assert f.equipment_check["solar_panel"] is True
    f.equipment_check["solar_panel"] = False
    cubesat.solar_charging = False
    with contextlib.redirect_stdout(io.StringIO()):
        f._task_enable_solar_panels()
    cubesat.solar_charging = True
    assert f.equipment_check["solar_panel"] is False



def test_overheat_forces_idle():
    f, cm, radio = make()
    cmd(radio, StateID.SCIENCE)
    step(f, cm, 1, 2)
    cubesat.temperature = 75.0
    step(f, cm, 30, 3)
    assert f.state == StateID.IDLE


def test_command_spam_is_harmless():
    """Ground repeats a code; every copy reaches the FSM but nothing changes after the first."""
    f, cm, radio = make()
    writes = []
    real = C._nvm_write_state
    C._nvm_write_state = lambda c: (writes.append(c), real(c))
    try:
        for _ in range(5):
            cmd(radio, StateID.SCIENCE)
        seen = []
        orig = f.command_state
        cm.on_state_command = lambda c: (seen.append(c), orig(c))
        step(f, cm, 1, 10)
    finally:
        C._nvm_write_state = real
    assert len(seen) == 5, "no dedup window any more: every copy is delivered"
    assert f.state == StateID.SCIENCE
    assert writes == [StateID.SCIENCE], "NVM written once, not once per repeat"


def test_deploy_command_spam_burns_once():
    f, cm, radio = make()
    for _ in range(4):
        cmd(radio, StateID.DEPLOY)
    step(f, cm, 1, 10)
    assert (
        len(burns) == 2
    ), "one cycle (both wires); repeats of DEPLOY must not re-arm the burn"



def test_stop_command_halts_tx_but_not_fsm():
    f, cm, radio = make()
    cm.push_telemetry(b"x")
    cmd(radio, StateID.STOP)
    step(f, cm, 1, 2)
    assert cm.state_code == C.STATE_STOP
    sent_before = len(radio.tx)
    step(f, cm, 1, 300)  # long enough for several TX windows
    assert len(radio.tx) == sent_before, "no transmissions while STOPped"
    assert f.state == StateID.IDLE  # FSM unaffected


def test_unknown_state_code_rejected():
    f, cm, radio = make()
    with contextlib.redirect_stdout(io.StringIO()):
        f.command_state(99)
    assert f.state == StateID.IDLE


def test_burn_error_retries_forever_then_recovers():
    f, cm, radio = make()
    burn_mode["fail"] = True
    step(f, cm, 30, int(24 * 3600 / 30))
    assert not burns and f.state == StateID.IDLE and not f.deployed
    assert f.burn_attempts >= 3, "kept retrying"
    burn_mode["fail"] = False
    step(f, cm, 30, int(3 * 3600 / 30))
    assert f.deployed


def test_burn_ok_but_silent_reburns_until_ground_heard():
    f, cm, radio = make()
    step(f, cm, 30, int(40 * 3600 / 30))
    assert len(burns) >= 6  # first burn + 12 h re-burns, two wires each
    n = len(burns)
    cmd(radio, StateID.IDLE)
    step(f, cm, 1, 2)
    assert f.last_ground_contact is not None
    step(f, cm, 30, int(48 * 3600 / 30))
    assert len(burns) == n  # contact stops the watchdog


def test_ground_deploy_command_rearms_burn():
    f, cm, radio = make()
    f.burn_attempts = 3
    n = len(burns)
    cmd(radio, StateID.DEPLOY)
    step(f, cm, 1, 3)
    assert f.state == StateID.DEPLOY and len(burns) == n + 2  # both wires


def test_sd_failure_is_detected():
    f, cm, radio = make()
    cubesat.sd_ok = False
    step(f, cm, 10, 380)
    assert not f.sd_card_initialized
    assert f.state == StateID.DEPLOY  # waits in DEPLOY, doesn't proceed without SD


def test_beacon_is_tinygs_packet_and_goes_out():
    f, cm, radio = make()
    f._task_beacon()
    step(f, cm, 1, C.CommsConfig.DEFAULT_RX_TICKS + 5)  # reach a TX window
    beacons = [p for p in radio.tx if p[0] == C.HDR_TELEMETRY]
    assert beacons, "beacon should be transmitted"
    body = beacons[0][1:]
    assert len(body) == 15 and body[:6] == b"STAC  "
    assert C._crc8(body[:-1]) == body[-1]


def test_snapshot_packet_layout():
    f, cm, radio = make()
    pkt = f.telemetry_packet()
    assert len(pkt) == 19 and pkt[0] == 3 and pkt[1] == StateID.IDLE
    assert pkt[18] == 0xFF  # no ground command yet


def test_status_battery_is_rounded_not_truncated():
    f, cm, radio = make()
    for v, expect in ((8.2, 820), (8.03, 803), (7.999, 800), (6.0, 600)):
        cubesat.battery_voltage = v
        assert struct.unpack(">H", f.telemetry_packet()[4:6])[0] == expect, v


def test_status_packet_shows_the_last_state_the_ground_commanded():
    f, cm, radio = make()
    f.command_state(StateID.COMMS)
    assert f.telemetry_packet()[18] == StateID.COMMS
    f.transition(StateID.IDLE)  # the FSM's own schedule moves on: the status still proves the command arrived
    pkt = f.telemetry_packet()
    assert pkt[1] == StateID.IDLE and pkt[18] == StateID.COMMS
    f.command_state(99)  # an invalid code is not recorded
    assert f.telemetry_packet()[18] == StateID.COMMS
    f.command_state(StateID.STOP)  # STOP is recorded too (it is a real command)
    assert f.telemetry_packet()[18] == StateID.STOP


def test_both_wires_fire_and_deploy_needs_both():
    f, cm, radio = make()
    step(f, cm, 10, 380)
    assert burn_wires[:2] == ["1", "2"] and f.deployed


def test_a_burn_that_returns_false_is_not_deployed():
    """BurnWire.cubesatBurn returns False (no exception) when nothing was driven; that must not count."""
    f, cm, radio = make()
    real = FakeBurnWire.setup
    FakeBurnWire.setup = lambda self: None  # the driver is never set up
    try:
        step(f, cm, 10, 380)
    finally:
        FakeBurnWire.setup = real
    assert not burns and not f.deployed, "nothing fired, so the antenna must not be marked deployed"
    assert Q._nvm[Q._NVM_DEPLOYED] != Q._DEPLOYED_MAGIC
    assert f.mission_time == 0


def test_wire2_failure_retries_only_wire2():
    f, cm, radio = make()
    burn_mode["fail_wire"] = "2"
    step(f, cm, 10, 380)
    assert burn_wires == ["1"] and not f.deployed
    assert Q._nvm[Q._NVM_DEPLOYED] != Q._DEPLOYED_MAGIC
    burn_mode["fail_wire"] = None
    step(f, cm, 30, int(3 * 3600 / 30))
    assert burn_wires == ["1", "2"], "wire 1 must not be fired again"
    assert f.deployed


def test_watchdog_reburns_both_wires():
    f, cm, radio = make()
    step(f, cm, 30, int(14 * 3600 / 30))  # one cycle, then 12 h of silence
    assert burn_wires[:4] == ["1", "2", "1", "2"]


def test_mission_time_starts_at_burn():
    f, cm, radio = make()
    step(f, cm, 10, 300)  # 3000 s of uptime, no burn yet
    assert f.mission_time == 0 and not f.deployed
    step(f, cm, 10, 80)
    assert f.deployed
    t0 = f.mission_time
    step(f, cm, 10, 10)
    assert abs((f.mission_time - t0) - 100) < 1e-6


def _reboot():
    with contextlib.redirect_stdout(io.StringIO()):
        return Q.QubeSatFSM()


def test_mission_time_survives_reboot():
    f, cm, radio = make()
    step(f, cm, 30, int(3 * 3600 / 30))
    elapsed = f.mission_time
    assert elapsed > 3600
    clock[0] = 0.0
    f2 = _reboot()
    assert 0 < f2.mission_time <= elapsed
    assert (
        elapsed - f2.mission_time <= Q.QubeSatFSM.MISSION_CLOCK_SAVE_S + 30
    ), "lose at most one save period"


def test_mission_time_ring_wraps_and_skips_a_torn_write():
    f, cm, radio = make()
    step(f, cm, 30, int(5 * 3600 / 30))  # ~20 saves: the 8-slot ring has wrapped
    saves_ok = f.mission_time
    # tear the newest record (power cut mid-write): the previous one must still load
    newest = Q._load_clock()[1]
    base = Q._NVM_CLOCK + newest * Q._CLOCK_SLOT_SIZE
    Q._nvm[base + 4] ^= 0xFF
    clock[0] = 0.0
    f2 = _reboot()
    assert 0 < f2.mission_time < saves_ok
    assert saves_ok - f2.mission_time <= 2 * Q.QubeSatFSM.MISSION_CLOCK_SAVE_S + 30


def test_fresh_nvm_ff_reads_as_nothing_saved():
    reset_world()
    for i in range(len(Q._nvm)):
        Q._nvm[i] = 0xFF
    f = _reboot()
    assert not f.deployed and f.mission_time == 0 and f.last_ground_contact is None


def test_ground_contact_survives_reboot_so_antenna_is_not_reburned():
    f, cm, radio = make()
    step(f, cm, 10, 380)
    cmd(radio, StateID.IDLE)
    step(f, cm, 1, 2)
    assert f.last_ground_contact is not None
    n = len(burns)
    clock[0] = 0.0
    f2 = _reboot()
    assert f2.last_ground_contact is not None
    step(f2, None, 30, int(36 * 3600 / 30))
    assert len(burns) == n, "ground was heard before the reboot; no re-burn"


def _set_mission_time(f, seconds):
    f._clock_base = seconds
    f._clock_started_at = f.uptime


def test_schedule_14_days_science_then_credit_rule():
    f, cm, radio = make()
    S = Q.QubeSatFSM
    for m in (0, 100, S.SCIENCE_ONLY_S - 1):
        _set_mission_time(f, m)
        assert f._scheduled_state() == StateID.SCIENCE
    _set_mission_time(f, S.SCIENCE_ONLY_S)
    f.state = StateID.IDLE
    f.science_credit = 0
    assert f._scheduled_state() == StateID.DIGIPEATER, "day 14 starts with no credit"
    f.science_credit = S.SCIENCE_MIN_RUN_S - 1
    assert f._scheduled_state() == StateID.DIGIPEATER, "not enough credit to start science"
    f.science_credit = S.SCIENCE_MIN_RUN_S
    assert f._scheduled_state() == StateID.SCIENCE
    f.state = StateID.SCIENCE
    f.science_credit = 1
    assert f._scheduled_state() == StateID.SCIENCE, "a running science stays while any credit is left"
    f.science_credit = 0
    assert f._scheduled_state() == StateID.DIGIPEATER


def test_digipeating_earns_a_quarter_second_and_science_spends_one():
    f, cm, radio = make()
    S = Q.QubeSatFSM
    _set_mission_time(f, S.SCIENCE_ONLY_S)
    f.state = StateID.DIGIPEATER
    f.science_credit = 0
    f._ledger_t = Q.time.monotonic()
    clock[0] += 100
    f._account_ledger()
    assert abs(f.science_credit - 25.0) < 1e-6  # 80% share: 100 s digipeating earns 25 s of science
    f.state = StateID.SCIENCE
    clock[0] += 10
    f._account_ledger()
    assert abs(f.science_credit - 15.0) < 1e-6
    f.state = StateID.IDLE  # other states neither earn nor spend
    clock[0] += 50
    f._account_ledger()
    assert abs(f.science_credit - 15.0) < 1e-6
    f.state = StateID.DIGIPEATER
    clock[0] += 100000  # a stall: counted as at most LEDGER_MAX_DT_S
    f._account_ledger()
    assert abs(f.science_credit - (15.0 + S.LEDGER_MAX_DT_S * 0.25)) < 1e-6
    f.state = StateID.SCIENCE
    f.science_credit = S.SCIENCE_CREDIT_MAX_S
    f.state = StateID.DIGIPEATER
    clock[0] += 100
    f._account_ledger()
    assert f.science_credit == S.SCIENCE_CREDIT_MAX_S, "banked credit is capped at one hour"


def test_digipeater_share_never_drops_below_the_target_after_two_weeks():
    f, cm, radio = make()
    step(f, cm, 10, 380)  # deploy
    assert f.deployed
    S = Q.QubeSatFSM
    _set_mission_time(f, S.SCIENCE_ONLY_S)
    digi = science = 0
    worst = 1.0
    longest_run = run = 0
    for _ in range(9000):  # 25 hours, 10 s per step
        step(f, cm, 10, 1)
        if f.state == StateID.DIGIPEATER:
            digi += 1
            run = 0
        elif f.state == StateID.SCIENCE:
            science += 1
            run += 10
            longest_run = max(longest_run, run)
        if digi + science:
            worst = min(worst, digi / float(digi + science))
    assert science > 0 and digi > 0
    assert worst >= S.DIGIPEATER_SHARE - 0.01, worst  # one tick of rounding at most
    assert longest_run <= S.SCIENCE_CREDIT_MAX_S + 30, longest_run  # never more than about an hour of science at once


def test_ground_commanded_science_spends_credit_and_the_rule_wins_back():
    f, cm, radio = make()
    step(f, cm, 10, 380)
    S = Q.QubeSatFSM
    _set_mission_time(f, S.SCIENCE_ONLY_S)
    step(f, cm, 10, 3)
    assert f.state == StateID.DIGIPEATER
    cmd(radio, StateID.SCIENCE)
    step(f, cm, 10, 1)
    # no credit: the next transition check puts it back
    step(f, cm, 10, 3)
    assert f.state == StateID.DIGIPEATER


def test_after_low_battery_returns_to_the_scheduled_state():
    f, cm, radio = make()
    step(f, cm, 10, 380)
    S = Q.QubeSatFSM
    _set_mission_time(f, S.SCIENCE_ONLY_S + 100)  # no credit yet: the schedule says DIGIPEATER
    cubesat.battery_voltage = 5.9
    step(f, cm, 30, 3)
    assert f.state == StateID.IDLE
    cubesat.battery_voltage = 8.4
    step(f, cm, 10, 3)
    assert f.state == StateID.DIGIPEATER


def test_science_state_also_sends_the_beacon_and_digipeater_pauses_the_carousel():
    f, cm, radio = make()
    step(f, cm, 10, 380)
    assert f.state == StateID.SCIENCE
    assert "Beacon" in [t.name for t in f.tasks]
    f.transition(StateID.DIGIPEATER)
    assert "Beacon" in [t.name for t in f.tasks]
    assert f.state == StateID.DIGIPEATER
    calls = []
    f._carousel_packet = lambda: calls.append(1)
    f._push_carousel()
    assert not calls, "no science chunks are queued while digipeating"


def _science_files():
    return sorted(
        os.path.join(CubeSat.sd_dir, n)
        for n in os.listdir(CubeSat.sd_dir)
        if n.startswith("mission")
    )


def _read_rows():
    rows = []
    for path in _science_files():
        with open(path) as fh:
            rows += [ln.strip().split(",") for ln in fh if ln.strip()]
    return [r for r in rows if r[0] != "mission_s"]


def test_science_sweeps_all_points_and_counts_completed_sweeps():
    f, cm, radio = make()
    cmd(radio, StateID.SCIENCE)
    step(f, cm, 1, 2)
    n_points = (f.SWEEP_END_MHZ - f.SWEEP_START_MHZ) // f.SWEEP_STEP_MHZ + 1
    step(f, cm, 10, n_points * 2 + 5)  # a bit over two full sweeps at 10 s per point
    assert f.sweeps_completed == 2
    rows = _read_rows()
    first = [r for r in rows if r[1] == "0"]
    assert [int(r[2]) for r in first] == list(
        range(2800, 2951)
    ), "every frequency once, in order"
    assert all(r[3] != "ERR" and r[4] != "ERR" for r in first)


def test_a_point_is_on_the_card_as_soon_as_it_is_measured():
    """Measuring and writing are one task: no sample waits in memory for a second task."""
    f, cm, radio = make()
    cmd(radio, StateID.SCIENCE)
    step(f, cm, 1, 2)
    before = len(_read_rows())
    with contextlib.redirect_stdout(io.StringIO()):
        f._task_receive_data()
    assert len(_read_rows()) == before + 1
    assert not hasattr(f, "latest_data")
    assert "Record to Memory" not in [t.name for t in f.tasks]


def test_every_sweep_goes_to_its_own_file_with_its_own_header():
    f, cm, radio = make()
    cmd(radio, StateID.SCIENCE)
    step(f, cm, 1, 2)
    n_points = (f.SWEEP_END_MHZ - f.SWEEP_START_MHZ) // f.SWEEP_STEP_MHZ + 1
    step(f, cm, 10, n_points * 2 + 5)  # a bit over two sweeps
    files = _science_files()
    assert len(files) == 3, "two complete sweeps and the start of a third"
    for path, sweep in zip(files[:2], ("0", "1")):
        with open(path) as fh:
            lines = [ln.strip() for ln in fh if ln.strip()]
        assert lines[0] == Q.QubeSatFSM.SCIENCE_FILE_HEADER
        rows = [ln.split(",") for ln in lines[1:]]
        assert len(rows) == n_points and {r[1] for r in rows} == {sweep}


def test_science_file_has_header_and_mission_time_column():
    f, cm, radio = make()
    cmd(radio, StateID.SCIENCE)
    step(f, cm, 1, 2)
    step(f, cm, 10, 5)
    with open(_science_files()[-1]) as fh:
        assert fh.readline().strip() == Q.QubeSatFSM.SCIENCE_FILE_HEADER


def test_science_records_after_a_reboot_without_passing_through_deploy():
    """After a reboot the FSM goes IDLE -> SCIENCE; the SD card must still get initialized."""
    f, cm, radio = make()
    step(f, cm, 10, 380)
    assert f.deployed
    clock[0] = 0.0
    f2 = _reboot()
    assert not f2.sd_card_initialized
    before = len(_read_rows())
    step(f2, None, 10, 30)
    assert f2.state == StateID.SCIENCE and f2.sd_card_initialized
    assert len(_read_rows()) > before


def test_payload_failure_is_recorded_counted_and_does_not_stop_the_sweep():
    f, cm, radio = make()
    cmd(radio, StateID.SCIENCE)
    step(f, cm, 1, 2)
    payload_mode["fail"] = True
    step(f, cm, 10, 6)
    assert f.payload_errors >= 5
    assert any(r[3] == "ERR" for r in _read_rows())
    assert f.current_sweep_freq > 2800, "the sweep keeps stepping"
    payload_mode["fail"] = False
    step(f, cm, 10, 2)
    assert f.payload_errors == 0
    pkt = f.telemetry_packet()
    assert pkt[-2] == 0, "payload error count is back to 0"


def test_telemetry_reports_sweep_progress_and_ground_contact():
    f, cm, radio = make()
    cmd(radio, StateID.SCIENCE)
    step(f, cm, 1, 2)
    step(f, cm, 10, 12)
    pkt = f.telemetry_packet()
    sweeps, point = pkt[13] << 8 | pkt[14], pkt[15]
    assert sweeps == 0 and point == f.current_sweep_freq - 2800 and point >= 10







class _CountingNVM(bytearray):
    writes = 0

    def __setitem__(self, k, v):
        _CountingNVM.writes += 1
        super().__setitem__(k, v)


def test_repeated_commands_do_not_rewrite_nvm():
    f, cm, radio = make()
    real = Q._nvm
    Q._nvm = _CountingNVM(real)
    try:
        cmd(radio, StateID.SCIENCE)
        step(f, cm, 1, 2)
        before = _CountingNVM.writes
        with contextlib.redirect_stdout(io.StringIO()):
            for _ in range(10):
                f.command_state(StateID.SCIENCE)
        assert _CountingNVM.writes == before, "same command again: no NVM writes"
    finally:
        Q._nvm = real


def _add_failing_task(f, fail_times):
    state = {"n": 0}

    def boom():
        state["n"] += 1
        if state["n"] <= fail_times:
            raise ValueError("bug")

    f.tasks = f.tasks + [Task("Boom", 9, 1, False, boom)]
    return state


def test_task_exception_is_isolated_and_counted():
    f, cm, radio = make()
    _add_failing_task(f, 3)
    step(
        f, cm, 1, 10
    )  # 3 failures, then it works: no fault, everything else kept running
    assert f.task_error_total == 3 and f.task_errors["Boom"] == 0
    assert f.fault_count == 0 and f.state == StateID.IDLE
    assert f.telemetry_packet()[17] == 3


def test_task_failing_repeatedly_is_a_fault_and_resets():
    f, cm, radio = make()
    _add_failing_task(f, 10**6)
    try:
        step(f, cm, 1, 20)
        raise AssertionError("expected a fault")
    except Q.FatalFault as e:
        assert "Boom" in str(e)
    assert f.fault_count == 1


def test_crash_loop_guard_keeps_the_board_up_degraded():
    f, cm, radio = make()
    f.crash_streak = f.RESET_STREAK_MAX
    _add_failing_task(f, 10**6)
    step(f, cm, 1, 30)  # would have reset; must not raise
    assert f.fault_count >= 1 and f.state == StateID.IDLE


def test_run_loop_resets_after_a_fault_and_remembers_the_crash():
    f, cm, radio = make()
    f.comms = cm
    _add_failing_task(f, 10**6)

    ticks = [0]

    def fake_sleep(dt):
        clock[0] += 1.0
        ticks[0] += 1
        if ticks[0] > 200:  # a broken watcher must fail this test, not hang it
            raise StopRun()

    real_sleep = time.sleep
    time.sleep = fake_sleep
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            try:
                f.run()
            except StopRun:
                pass
    finally:
        time.sleep = real_sleep
    assert len(CubeSat.micro.resets) == 1
    assert cubesat.c_state_err == 1
    assert Q._load_streak() == 1, "the crash is remembered across the reset"


def test_streak_clears_after_healthy_uptime():
    reset_world()
    Q._save_streak(2)
    f = _reboot()
    assert f.crash_streak == 2
    step(f, None, 60, int((Q.QubeSatFSM.HEALTHY_UPTIME_S + 120) / 60))
    assert f.crash_streak == 0 and Q._load_streak() == 0


def test_fresh_nvm_streak_is_zero():
    reset_world()
    for i in range(len(Q._nvm)):
        Q._nvm[i] = 0xFF
    assert _reboot().crash_streak == 0


def test_comms_exception_does_not_kill_the_loop():
    f, cm, radio = make()
    cm.update = lambda: (_ for _ in ()).throw(RuntimeError("comms bug"))
    step(f, cm, 1, 3)
    assert f.task_errors["Comms"] == 3 and f.state == StateID.IDLE


def test_radio_errors_trigger_reconfigure_then_recover():
    f, cm, radio = make()
    calls = []
    cm.reconfigure = lambda: calls.append(1)
    radio.fail = True
    step(f, cm, 1, 70)  # radio health runs every 60 s
    assert cm.radio_errors >= 3 and not f.equipment_check["radio"]
    assert calls, "radio settings should be re-applied"
    radio.fail = False
    step(f, cm, 1, 130)
    assert cm.radio_errors == 0 and f.equipment_check["radio"] is True
    assert f.radio_reconfigs == 0


def test_radio_that_never_recovers_is_a_fault():
    f, cm, radio = make()
    cm.reconfigure = lambda: None  # reconfigure "works" but the radio stays broken
    radio.fail = True
    try:
        step(f, cm, 1, 60 * 6)
        raise AssertionError("expected a fault")
    except Q.FatalFault as e:
        assert "radio" in str(e)


def test_beacon_sends_unknown_for_a_missing_sensor_not_zero():
    f, cm, radio = make()
    cubesat.temperature = None  # the IMU did not start
    f._task_beacon()
    pkt = cm._telem_q.pop()
    assert pkt[9] == 0xFF, "temperature unknown"
    assert (
        pkt[7:9] == b"\x1f\xf8" or pkt[7] * 256 + pkt[8] == 8200
    ), "battery still reported"
    cubesat.temperature = 25.0


def test_ground_command_equal_to_the_stored_state_still_reaches_the_fsm():
    """The first command after boot often equals the stored code; a dedup in Comms would drop it."""
    f, cm, radio = make()
    assert cm.state_code == StateID.IDLE
    step(
        f, cm, 10, 380
    )  # deployed; Comms still holds the code IDLE (the last ground command)
    assert f.deployed and f.last_ground_contact is None
    cmd(radio, StateID.IDLE)
    step(f, cm, 1, 2)
    assert f.last_ground_contact is not None, "the antenna watchdog must see the ground"


def test_sd_nearly_full_deletes_oldest_file_only():
    f, cm, radio = make()
    with contextlib.redirect_stdout(io.StringIO()):
        for _ in range(3):  # three older science files
            f._task_init_sd_card()
    older = _science_files()[:-1]
    assert len(older) == 2
    free = [0]  # pretend the card is full until two files are gone
    real = Q._sd_free_bytes
    Q._sd_free_bytes = lambda d: free[0] if len(_science_files()) > 2 else 10**9
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            f._record_point(0, 2800, 0.1, 1e-6)
    finally:
        Q._sd_free_bytes = real
    left = _science_files()
    assert os.path.basename(older[0]) not in [
        os.path.basename(p) for p in left
    ], "oldest deleted"
    assert os.path.basename(older[1]) in [
        os.path.basename(p) for p in left
    ], "stopped once there was room"
    assert os.path.basename(f.log_file) in [
        os.path.basename(p) for p in left
    ], "current file never deleted"
    assert len(_read_rows()) == 1, "the sample was still recorded"


def test_sd_with_room_deletes_nothing():
    f, cm, radio = make()
    with contextlib.redirect_stdout(io.StringIO()):
        for _ in range(3):
            f._task_init_sd_card()
        n = len(_science_files())
        f._record_point(0, 2800, 0.1, 1e-6)
    assert len(_science_files()) == n


def test_all_modules_share_one_hardware_object():
    import pycubed

    assert Q.cubesat is C.cubesat is pycubed.cubesat


def test_burnwire_uses_the_shared_hardware_import():
    src = open("BurnWire.py").read()
    compile(src, "BurnWire.py", "exec")
    assert "import pycubed" in src and "pycubed.cubesat" in src
    assert "lib.pycubed" not in src


def test_bench_main_runs_the_fsm_without_energising_the_burn_wire():
    import bench_main

    cubesat.radio1 = Radio()
    real = Q.BurnWire
    cls = Q.QubeSatFSM
    saved = (
        cls.DEPLOY_AFTER_IDLE_S,
        cls.SCIENCE_MIN_RUN_S,
        cls.SCIENCE_ONLY_S,
    )  # build() changes class constants
    try:
        reset_world()
        bench_main.DEPLOY_AFTER_S = 60
        with contextlib.redirect_stdout(io.StringIO()):
            fsm, comms = bench_main.build()
        assert (
            comms.state_code == C.STATE_IDLE
        ), "fresh NVM reads as STOP; bench forces the radio on"
        step(fsm, comms, 10, 12)
        assert fsm.deployed, "DEPLOY_AFTER_S applied"
        assert not burns, "the real burn wire must not be driven on the bench"
        assert Q.BurnWire is bench_main._DryBurn
    finally:
        Q.BurnWire = real
        cls.DEPLOY_AFTER_IDLE_S, cls.SCIENCE_MIN_RUN_S, cls.SCIENCE_ONLY_S = saved
        del cubesat.radio1


def test_real_run_loop():
    """Drives QubeSatFSM.run() itself (not a copy of its loop) for ~70 min of fake time."""
    f, cm, radio = make()
    f.comms = cm
    ticks = [0]

    def fake_sleep(dt):
        clock[0] += 10.0  # each loop iteration = 10 s of fake time
        ticks[0] += 1
        if ticks[0] >= 440:
            raise StopRun()

    real_sleep = time.sleep
    time.sleep = fake_sleep
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            try:
                f.run()
            except StopRun:
                pass
    finally:
        time.sleep = real_sleep
    assert f.deployed, "run() should have reached DEPLOY and burned"
    assert f.uptime > 3600
    assert (
        0 < f.mission_time < f.uptime
    ), "mission time counts from the burn, not from boot"
    assert f.state in (StateID.SCIENCE, StateID.COMMS)


# ---------------------------------------------------------------- science downlink carousel
def _science_run(f, cm, radio, sweeps, extra_points=0):
    """Deploy (so the mission clock runs), then measure `sweeps` full sweeps plus a few points of the next."""
    cmd(radio, StateID.DEPLOY)
    step(f, cm, 1, 3)
    assert f.deployed
    cmd(radio, StateID.SCIENCE)
    step(f, cm, 1, 2)
    step(f, cm, 10, f._sweep_points() * sweeps + extra_points + 3)


def _sweep_keys():
    """(boot, t0) of every sweep on the card, oldest first, as the ground would name them."""
    return [(int(r[5]), int(float(r[0]))) for r in _read_rows() if r[2] == "2800"]


def _capture(f, accept=lambda n: True):
    """Replace the telemetry queue with a list; returns it. `accept(n)` False = queue full on call n."""
    got = []

    def push(p):
        if not accept(len(got)):
            return False
        got.append(bytes(p))
        return True

    f.comms.push_telemetry = push
    f._car_pos = 0  # real TX windows during the run already advanced it
    return got


def _windows(f, n):
    with contextlib.redirect_stdout(io.StringIO()):
        for i in range(n):
            f._on_tx_window(i + 1, 1000)  # cadence 1000: no status packet, chunks only


def _chunks(got):
    return [PR.decode_downlink(p, has_header=False) for p in got if p and p[0] == PR.TYPE_SWEEP_CHUNK]


def _key(chunk):
    return (chunk["boot"], chunk["t0"])


def _deliver(f, keys):
    with contextlib.redirect_stdout(io.StringIO()):
        f.command_delivered(keys)


def test_science_rows_carry_the_boot_counter():
    f, cm, radio = make()
    _science_run(f, cm, radio, 1)
    assert all(r[5] == str(f.boot_count) for r in _read_rows())


def test_carousel_sends_a_finished_sweep_and_it_matches_the_sd_file():
    f, cm, radio = make()
    _science_run(f, cm, radio, 1, extra_points=5)
    assert f.sweeps_completed == 1
    got = _capture(f)
    _windows(f, 4)  # 4 windows x 4 chunks >= the 13 chunks of a sweep
    chunks = _chunks(got)
    assert len(chunks) == 16 and all(c is not None for c in chunks)
    rows = [r for r in _read_rows() if r[1] == "0"]
    key = (int(rows[0][5]), int(float(rows[0][0])))
    coll = PR.SweepCollector()
    for c in chunks:
        coll.add(c)
    assert coll.complete(key)
    pts = coll.points(key)
    assert len(pts) == 151
    for (freq_hz, contrast, pd), row in zip(pts, rows):
        assert freq_hz == int(row[2]) * 1_000_000
        assert abs(contrast - float(row[3])) < 1e-6
        assert abs(pd - float(row[4])) <= abs(float(row[4])) * 1e-6


def test_carousel_never_sends_the_sweep_being_measured():
    f, cm, radio = make()
    _science_run(f, cm, radio, 0, extra_points=70)  # halfway through the first sweep
    got = _capture(f)
    _windows(f, 5)
    assert got == []


def test_carousel_sends_nothing_before_any_data_but_the_status_packet_still_goes():
    f, cm, radio = make()
    got = _capture(f)
    with contextlib.redirect_stdout(io.StringIO()):
        f._on_tx_window(1, 1)
    assert len(got) == 1 and got[0][0] == 0x03  # the status packet only


def test_carousel_takes_turns_between_sweeps_and_repeats_forever():
    f, cm, radio = make()
    _science_run(f, cm, radio, 2, extra_points=5)
    got = _capture(f)
    _windows(f, 20)  # 80 chunks over 2 finished sweeps x 13 chunks = 26 per round
    counts = {}
    for c in _chunks(got):
        counts[(_key(c), c["first"])] = counts.get((_key(c), c["first"]), 0) + 1
    assert len(counts) == 26, "every chunk of both sweeps"
    assert max(counts.values()) - min(counts.values()) <= 1, "taking turns, nobody starved"
    assert min(counts.values()) >= 3


def test_carousel_offers_only_the_newest_finished_sweeps_up_to_the_limit():
    f, cm, radio = make()
    k = f.CAROUSEL_SWEEPS
    _science_run(f, cm, radio, k + 2, extra_points=5)
    got = _capture(f)
    _windows(f, 20 * k)
    keys = sorted({_key(c) for c in _chunks(got)})
    on_card = _sweep_keys()
    assert len(on_card) == k + 3 and len(keys) == k
    assert keys == on_card[-1 - k : -1], "the newest FINISHED sweeps (not the one still being measured)"


def test_delivered_names_sweeps_one_by_one_it_is_not_cumulative():
    f, cm, radio = make()
    _science_run(f, cm, radio, 2, extra_points=5)
    older, newer = _sweep_keys()[:2]
    got = _capture(f)
    # the ground holds only the NEWER sweep: the older one, never heard, must keep being sent
    _deliver(f, [newer])
    _windows(f, 8)
    assert {_key(c) for c in _chunks(got)} == {older}
    del got[:]
    _deliver(f, [older])
    _windows(f, 3)
    assert got == [], "both delivered: nothing to repeat"


def test_delivered_sweeps_stay_on_the_card():
    f, cm, radio = make()
    _science_run(f, cm, radio, 2, extra_points=5)
    before = _science_files()
    _deliver(f, _sweep_keys()[:2])
    assert _science_files() == before and len(_read_rows()) >= 2 * 151


def test_delivered_from_the_current_boot_with_a_future_time_is_ignored():
    f, cm, radio = make()
    _science_run(f, cm, radio, 1, extra_points=5)
    _deliver(f, [(f.boot_count, 10**9)])  # later than mission time: would silence a sweep that does not exist yet
    assert f._delivered == []
    _deliver(f, [(f.boot_count + 1, 10**9)])  # another boot: cannot be checked, accepted
    assert f._delivered == [(f.boot_count + 1, 10**9)]


def test_the_delivered_list_is_bounded():
    f, cm, radio = make()
    _science_run(f, cm, radio, 1, extra_points=5)
    for i in range(f.CAROUSEL_DELIVERED_KEPT + 10):
        _deliver(f, [(200, i)])
    assert len(f._delivered) == f.CAROUSEL_DELIVERED_KEPT
    assert f._delivered[-1] == (200, f.CAROUSEL_DELIVERED_KEPT + 9) and (200, 0) not in f._delivered


def test_a_full_queue_keeps_its_place_so_no_chunk_is_skipped():
    f, cm, radio = make()
    _science_run(f, cm, radio, 1, extra_points=5)
    got = _capture(f, accept=lambda n: n % 4 < 2)  # room for 2 of every 4 attempts, a different 2 each window
    seen = []
    for _ in range(40):
        before = len(got)
        _windows(f, 1)
        seen += [c["first"] for c in _chunks(got[before:])]
        del got[:]
    expected = [i * 12 for i in range(13)]
    assert seen[: len(expected)] == expected, "chunks come out in order, none skipped"


def test_a_sweep_cut_short_by_a_reboot_is_sent_with_nan_for_what_is_missing():
    f, cm, radio = make()
    _science_run(f, cm, radio, 0, extra_points=60)  # 63 points of the first sweep, then the board resets
    clock[0] = 0.0
    f2 = _reboot()
    f2.attach_comms(cm)
    step(f2, None, 10, 5)
    got = _capture(f2)
    _windows(f2, 4)
    coll = PR.SweepCollector()
    for c in _chunks(got):
        coll.add(c)
    (key,) = coll.sweeps.keys()
    pts = coll.points(key)
    assert pts is not None and len(pts) == 151
    have = [p for p in pts if p[1] == p[1]]
    assert 55 <= len(have) <= 66, "the points measured before the reset; NaN for the rest"


def test_failed_payload_points_go_out_as_nan():
    f, cm, radio = make()
    payload_mode["fail"] = True
    _science_run(f, cm, radio, 1, extra_points=5)
    payload_mode["fail"] = False
    got = _capture(f)
    _windows(f, 4)
    coll = PR.SweepCollector()
    for c in _chunks(got):
        coll.add(c)
    (key,) = coll.sweeps.keys()
    assert all(p[1] != p[1] and p[2] != p[2] for p in coll.points(key))


def test_a_delivered_command_from_comms_counts_as_ground_contact():
    f, cm, radio = make()
    cmd(radio, StateID.DEPLOY)
    step(f, cm, 1, 3)
    assert f.deployed
    f.last_ground_contact = None
    body = PR.delivered_body([(7, 10)])
    with contextlib.redirect_stdout(io.StringIO()):
        f._on_comms_command(PR.CMD_DELIVERED, body + bytes([PR.crc8(body)]))
    assert f._delivered == [(7, 10)] and f.last_ground_contact is not None
    with contextlib.redirect_stdout(io.StringIO()):
        f._on_comms_command(0x01, bytes([0x01, 1, 254, 0]))  # some other command: not ours
    assert f._delivered == [(7, 10)]


def test_a_chunk_is_built_from_the_card_one_at_a_time_not_the_whole_sweep():
    f, cm, radio = make()
    _science_run(f, cm, radio, 1, extra_points=5)
    pos = f._car_pos
    pkt = f._carousel_packet()
    assert len(pkt) == 20 + 8 * PR.POINTS_PER_CHUNK
    assert f._car_pos == pos, "building a chunk does not advance the position"


if __name__ == "__main__":
    tests = [(n, fn) for n, fn in sorted(globals().items()) if n.startswith("test_")]
    failed = 0
    for name, fn in tests:
        try:
            fn()
            print("PASS", name)
        except Exception as e:
            failed += 1
            import traceback

            print("FAIL", name, "->", repr(e))
            traceback.print_exc()
    print("\n%d/%d passed" % (len(tests) - failed, len(tests)))
    sys.exit(1 if failed else 0)
