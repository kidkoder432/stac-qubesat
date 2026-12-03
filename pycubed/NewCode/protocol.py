"""
protocol.py: the science-data messages from the satellite to the ground.

One small file with no hardware imports, so the SAME code runs on the PyCubed (CircuitPython 8.2.10)
and on the ground laptop. Style follows PayloadUART.py: fixed layouts, a type byte first, a checksum
byte last. The checksum is Tyler's CRC-8 (the beacon uses it), so one function checks everything.

DESIGN (Dec 2): the satellite can transmit whenever it likes, and any TinyGS station in the world may
hear it, but the ground can only uplink a few times a day, by direct contact. So there is NO per-packet
acknowledgement. The satellite repeats its data (a "carousel") and every packet can be used ON ITS OWN: a
station that hears one packet out of a sweep still gets those points, with their frequencies, and the
ground merges whatever different stations caught. The carousel works with no ack at all.

OPTIONAL, at a ground contact: an ack that NAMES the sweeps the ground holds complete (see below). The
satellite then stops repeating exactly those sweeps and spends its airtime on the rest. It never deletes
data because of it (the SD card is only cleared when it is full). It is a list, not "everything up to X":
a cumulative ack would wrongly cover an older sweep the ground never heard a single packet of.

DOWNLINK  (in the LoRa telemetry queue; Comms puts 0xD0 in front when sending)

    sweep chunk   [0x11][boot u8][t0 u32][start_hz u32][step_mhz u32][n_points u16][first u16][count u8]
                  [count x (contrast f32, pd f32)][crc8]                                   20 + 8*count bytes

  (boot, t0) names the sweep: boot = the board's boot counter, t0 = mission time (seconds) when the sweep
              started. Mission time can step back after a reset, but not within one boot, so the pair is unique.
  start_hz    frequency of point 0, in Hz (2.87e9 fits a u32)
  step_mhz    spacing in MILLIhertz, so both the 1 MHz sweep (1_000_000_000) and the fine sweep (about 99)
              fit a u32
  n_points    points in the whole sweep; first = index of the first point in this chunk
  A missing point is NaN. All numbers are big-endian (like the status packet). crc8 covers every byte
  before it (not the 0xD0 that Comms adds).

UPLINK  (inside the encrypted 0xC0 command; this file builds only the body)

    delivered     [0x04][n u8][n x (boot u8, t0 u32)][~n]    (+ crc8 added by the command builder)

  "The ground holds these n sweeps complete" (n up to 8, so the command fits one FSK packet; send several
  commands for more). The byte before the crc is ~n because Comms.py checks that byte 1 XOR the
  second-to-last byte is 0xFF.

PLACEHOLDERS, not agreed with Tyler yet: the type values 0x11 and 0x04 and POINTS_PER_CHUNK (12 points = 116
bytes; whether TinyGS passes packets that size is an open question). Changing them only needs this file.
"""

import struct

TYPE_SWEEP_CHUNK = 0x11
CMD_DELIVERED = 0x04

HDR_TELEMETRY = 0xD0  # added by Comms on the way out; decode_downlink can strip it

POINTS_PER_CHUNK = 12  # 12 points = 96 data bytes, 116 bytes per chunk packet
MAX_DELIVERED = 8  # sweeps named in one delivered command

_CHUNK_FIXED = 20  # bytes in a chunk besides the points: type, boot, t0, start, step, n, first, count, crc


def crc8(data):
    """CRC-8, polynomial 0x07, start value 0xFF. The same as _crc8 in Comms.py."""
    crc = 0xFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            if crc & 0x80:
                crc = ((crc << 1) ^ 0x07) & 0xFF
            else:
                crc = (crc << 1) & 0xFF
    return crc


# ---------------------------------------------------------------- satellite side
def n_chunks_for(n_points):
    return (n_points + POINTS_PER_CHUNK - 1) // POINTS_PER_CHUNK


def sweep_chunk(boot, t0, start_hz, step_mhz, n_points, first, contrast, pd):
    """
    One packet: points first .. first+len(contrast)-1 of a sweep of n_points. `contrast` and `pd` are
    equal-length sequences of floats (float('nan') for a point that was not measured). Small enough to
    build one at a time from the SD card, so the whole sweep never has to be in memory.
    """
    count = len(contrast)
    if len(pd) != count or not 0 < count < 256:
        raise ValueError("contrast and pd must be the same length, 1..255")
    body = bytearray(
        struct.pack(
            ">BBIIIHHB", TYPE_SWEEP_CHUNK, boot & 0xFF, t0 & 0xFFFFFFFF, start_hz, step_mhz, n_points, first, count
        )
    )
    for i in range(count):
        body += struct.pack(">ff", contrast[i], pd[i])
    return bytes(body) + bytes([crc8(body)])


def sweep_packets(boot, t0, start_hz, step_mhz, contrast, pd):
    """Every chunk of one sweep, in order."""
    n = len(contrast)
    if len(pd) != n:
        raise ValueError("contrast and pd must be the same length")
    packets = []
    for first in range(0, n, POINTS_PER_CHUNK):
        hi = min(n, first + POINTS_PER_CHUNK)
        packets.append(sweep_chunk(boot, t0, start_hz, step_mhz, n, first, contrast[first:hi], pd[first:hi]))
    return packets


def parse_delivered(plaintext):
    """
    A decrypted uplink command that Comms has already verified (complement byte and CRC-8). Returns the
    list of (boot, t0) the ground holds, or None if it is not a well-formed "delivered" command.
    """
    if len(plaintext) < 4 or plaintext[0] != CMD_DELIVERED:
        return None
    n = plaintext[1]
    if not 0 < n <= MAX_DELIVERED or len(plaintext) != 2 + 5 * n + 2:
        return None
    return [struct.unpack(">BI", bytes(plaintext[2 + 5 * i : 7 + 5 * i])) for i in range(n)]


# ---------------------------------------------------------------- ground side
def decode_downlink(packet, has_header=True):
    """
    Check and decode one received downlink packet. Returns a dict, or None if it is not one of ours
    or its CRC fails. `has_header`: the packet still starts with the 0xD0 that Comms adds.
    """
    data = bytes(packet)
    if has_header:
        if not data or data[0] != HDR_TELEMETRY:
            return None
        data = data[1:]
    if len(data) < _CHUNK_FIXED or crc8(data[:-1]) != data[-1]:
        return None
    if data[0] != TYPE_SWEEP_CHUNK:
        return None
    try:
        _, boot, t0, start_hz, step_mhz, n_points, first, count = struct.unpack(">BBIIIHHB", data[:19])
        if count == 0 or len(data) != _CHUNK_FIXED + 8 * count or first + count > n_points:
            return None
        points = [struct.unpack(">ff", data[19 + 8 * i : 27 + 8 * i]) for i in range(count)]
    except Exception:
        return None
    return {
        "kind": "sweep_chunk",
        "boot": boot,
        "t0": t0,
        "start_hz": start_hz,
        "step_mhz": step_mhz,
        "n_points": n_points,
        "first": first,
        "points": points,
    }


class SweepCollector:
    """
    Merges chunks as they arrive, from any station, in any order, with duplicates, from several
    sweeps at once (the satellite's carousel interleaves them). Feed it dicts from decode_downlink.
    Sweeps are named by key = (boot, t0). Works per POINT, so chunks cut at different places still merge.
    """

    def __init__(self):
        self.sweeps = {}  # key -> {"start_hz", "step_mhz", "n_points", "pts": {index: (contrast, pd)}}

    def add(self, decoded):
        """Returns the number of NEW points this packet added (0 for a duplicate or a bad packet)."""
        if decoded is None or decoded.get("kind") != "sweep_chunk":
            return 0
        key = (decoded["boot"], decoded["t0"])
        sw = self.sweeps.get(key)
        if sw is None:
            sw = {
                "start_hz": decoded["start_hz"],
                "step_mhz": decoded["step_mhz"],
                "n_points": decoded["n_points"],
                "pts": {},
            }
            self.sweeps[key] = sw
        elif (sw["start_hz"], sw["step_mhz"], sw["n_points"]) != (
            decoded["start_hz"],
            decoded["step_mhz"],
            decoded["n_points"],
        ):
            return 0  # same key but a different sweep description: do not mix them
        new = 0
        for i, point in enumerate(decoded["points"]):
            idx = decoded["first"] + i
            if idx not in sw["pts"]:
                sw["pts"][idx] = point
                new += 1
        return new

    def missing(self, key):
        """Point indexes of that sweep not received yet (None if the sweep is unknown)."""
        sw = self.sweeps.get(key)
        if sw is None:
            return None
        return [i for i in range(sw["n_points"]) if i not in sw["pts"]]

    def complete(self, key):
        m = self.missing(key)
        return m is not None and not m

    def complete_keys(self):
        """The sweeps that can be named in a delivered command, oldest boot/time first."""
        return sorted(k for k in self.sweeps if self.complete(k))

    def points(self, key, only_complete=True):
        """
        [(freq_hz, contrast, pd), ...] in frequency order. With only_complete (the default) returns None
        until every point has arrived; otherwise returns what there is, in order.
        """
        sw = self.sweeps.get(key)
        if sw is None or (only_complete and not self.complete(key)):
            return None
        step = sw["step_mhz"] / 1000.0
        return [
            (sw["start_hz"] + i * step, sw["pts"][i][0], sw["pts"][i][1]) for i in sorted(sw["pts"])
        ]


def delivered_body(keys):
    """Plaintext body of the uplink "delivered" command (before the command builder adds the CRC-8)."""
    keys = list(keys)
    if not 0 < len(keys) <= MAX_DELIVERED:
        raise ValueError("a delivered command names 1..%d sweeps" % MAX_DELIVERED)
    body = bytearray([CMD_DELIVERED, len(keys)])
    for boot, t0 in keys:
        body += struct.pack(">BI", boot & 0xFF, t0 & 0xFFFFFFFF)
    body.append((~len(keys)) & 0xFF)
    return bytes(body)
