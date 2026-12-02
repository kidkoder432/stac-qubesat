"""
protocol.py: the science-data messages between the satellite and the ground.

One small file with no hardware imports, so the SAME code runs on the PyCubed (CircuitPython 8.2.10)
and on the ground laptop. Style follows PayloadUART.py: fixed layouts, a type byte first, a checksum
byte last. The checksum is Tyler's CRC-8 (the beacon uses it), so one function checks everything.

DOWNLINK  (satellite -> ground, in the LoRa telemetry queue; Comms puts 0xD0 in front when sending)

    sweep header   [0x10][sweep_id u16][n_points u16][start_hz u32][step_mhz u32][n_packets u8][crc8]   15 bytes
    sweep chunk    [0x11][sweep_id u16][index u8][count u8][count x (contrast f32, pd f32)][crc8]       6 + 8*count

  All numbers are big-endian (like the status packet). step_mhz is in MILLIhertz so both the 1 MHz
  sweep (1_000_000_000) and the fine sweep (about 99) fit a u32. A missing point is NaN.
  Packet 0 is the header, packets 1..n_chunks are the data. crc8 covers every byte before it
  (not the 0xD0 that Comms adds). One 151-point sweep is 14 packets.

UPLINK    (ground -> satellite, inside the encrypted 0xC0 command; this file builds only the body)

    sweep ack      [0x04][sweep_id lo][sweep_id hi][mask lo][mask hi][~sweep_id lo]    (+ crc8 added by the command builder)

  Bit i of the mask is 1 when the ground has packet i of that sweep. The command checks in Comms.py
  want byte 1 complemented at the second-to-last byte, which is why ~sweep_id lo is last.

PLACEHOLDERS, not agreed with Tyler yet: the type values 0x10, 0x11 and command id 0x04, and
POINTS_PER_CHUNK. Changing them only needs this file.
"""

import struct

TYPE_SWEEP_HEADER = 0x10
TYPE_SWEEP_CHUNK = 0x11
CMD_SWEEP_ACK = 0x04

HDR_TELEMETRY = 0xD0  # added by Comms on the way out; decode_downlink can strip it

POINTS_PER_CHUNK = 12  # 12 points = 96 data bytes, 102 bytes per chunk packet
MAX_PACKETS = 16  # the ack mask is 16 bits: packet 0 (header) + up to 15 chunks

_NAN = float("nan")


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


def _seal(body):
    return bytes(body) + bytes([crc8(body)])


def _is_nan(x):
    return x != x


# ---------------------------------------------------------------- satellite side
def n_packets_for(n_points):
    chunks = (n_points + POINTS_PER_CHUNK - 1) // POINTS_PER_CHUNK
    return 1 + chunks


def sweep_packets(sweep_id, start_hz, step_mhz, contrast, pd):
    """
    All packets for one sweep, index 0 = header. `contrast` and `pd` are equal-length sequences of
    floats (use float('nan') for a point that was not measured). Raises ValueError if the sweep does
    not fit in MAX_PACKETS packets.
    """
    n = len(contrast)
    if len(pd) != n:
        raise ValueError("contrast and pd must be the same length")
    total = n_packets_for(n)
    if total > MAX_PACKETS:
        raise ValueError("sweep needs %d packets, the ack mask holds %d" % (total, MAX_PACKETS))
    packets = [
        _seal(
            struct.pack(
                ">BHHIIB", TYPE_SWEEP_HEADER, sweep_id & 0xFFFF, n, start_hz, step_mhz, total
            )
        )
    ]
    for chunk in range(total - 1):
        lo = chunk * POINTS_PER_CHUNK
        hi = min(n, lo + POINTS_PER_CHUNK)
        body = bytearray(struct.pack(">BHBB", TYPE_SWEEP_CHUNK, sweep_id & 0xFFFF, chunk + 1, hi - lo))
        for i in range(lo, hi):
            body += struct.pack(">ff", contrast[i], pd[i])
        packets.append(_seal(body))
    return packets


def parse_sweep_ack(plaintext):
    """
    The satellite's check of a decrypted uplink command. `plaintext` is what Comms._handle_command
    has already verified (complement byte and CRC-8). Returns (sweep_id, mask) or None.
    """
    if len(plaintext) != 7 or plaintext[0] != CMD_SWEEP_ACK:
        return None
    sweep_id = plaintext[1] | (plaintext[2] << 8)
    mask = plaintext[3] | (plaintext[4] << 8)
    return sweep_id, mask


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
    if len(data) < 2 or crc8(data[:-1]) != data[-1]:
        return None
    kind = data[0]
    try:
        if kind == TYPE_SWEEP_HEADER and len(data) == 15:
            _, sweep_id, n_points, start_hz, step_mhz, n_packets = struct.unpack(">BHHIIB", data[:-1])
            return {
                "kind": "sweep_header",
                "sweep_id": sweep_id,
                "n_points": n_points,
                "start_hz": start_hz,
                "step_mhz": step_mhz,
                "n_packets": n_packets,
            }
        if kind == TYPE_SWEEP_CHUNK and len(data) >= 6:
            _, sweep_id, index, count = struct.unpack(">BHBB", data[:5])
            if len(data) != 6 + 8 * count:
                return None
            points = [struct.unpack(">ff", data[5 + 8 * i : 13 + 8 * i]) for i in range(count)]
            return {"kind": "sweep_chunk", "sweep_id": sweep_id, "index": index, "points": points}
    except Exception:
        return None
    return None


class SweepAssembler:
    """
    Collects the packets of one sweep as they arrive (any order, duplicates fine). Feed it the dicts
    from decode_downlink. Packets of a different sweep_id are ignored until reset().
    """

    def __init__(self):
        self.reset()

    def reset(self):
        self.sweep_id = None
        self.header = None
        self.chunks = {}

    def add(self, decoded):
        """Returns True if the packet was new and was kept."""
        if decoded is None:
            return False
        if self.sweep_id is None:
            self.sweep_id = decoded["sweep_id"]
        if decoded["sweep_id"] != self.sweep_id:
            return False
        if decoded["kind"] == "sweep_header":
            new = self.header is None
            self.header = decoded
            return new
        if decoded["kind"] == "sweep_chunk":
            new = decoded["index"] not in self.chunks
            self.chunks[decoded["index"]] = decoded["points"]
            return new
        return False

    def have_mask(self):
        """16-bit mask of the packets held: bit 0 the header, bit i chunk i."""
        mask = 1 if self.header is not None else 0
        for index in self.chunks:
            if index < MAX_PACKETS:
                mask |= 1 << index
        return mask

    def missing(self):
        """Packet indexes still needed, or None while the header (so the total) is not known."""
        if self.header is None:
            return None
        return [i for i in range(self.header["n_packets"]) if not (self.have_mask() >> i) & 1]

    def complete(self):
        m = self.missing()
        return m is not None and not m

    def points(self):
        """[(freq_hz, contrast, pd), ...] once complete(); NaN stays NaN. step_mhz is millihertz."""
        if not self.complete():
            return None
        out = []
        step = self.header["step_mhz"] / 1000.0
        i = 0
        for index in range(1, self.header["n_packets"]):
            for contrast, pd in self.chunks[index]:
                out.append((self.header["start_hz"] + i * step, contrast, pd))
                i += 1
        return out


def sweep_ack_body(sweep_id, mask):
    """Plaintext body of the uplink ack, before the command builder adds the CRC-8 and encrypts."""
    lo = sweep_id & 0xFF
    return bytes([CMD_SWEEP_ACK, lo, (sweep_id >> 8) & 0xFF, mask & 0xFF, (mask >> 8) & 0xFF, (~lo) & 0xFF])
