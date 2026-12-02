"""
Desktop tests for protocol.py (the science-data messages).

Run from this directory:   python3 test_protocol.py

The uplink ack is also pushed through the real Comms command path (AES, complement byte, CRC-8), so
the test fails if the layout would be rejected by the satellite.
"""

import math
import random
import sys
import types
import unittest

sys.path.insert(0, ".")

import protocol as P

# Comms.py imports the board object from pycubed; give it a fake one.
_fake_pycubed = types.ModuleType("pycubed")
_fake_pycubed.cubesat = types.SimpleNamespace(hardware={"Radio1": True}, radio1=None)
sys.modules["pycubed"] = _fake_pycubed
import Comms


def make_sweep(n=151, seed=1):
    rng = random.Random(seed)
    contrast = [1.0 - 0.1 * rng.random() for _ in range(n)]
    pd = [2.3e-7 * (0.9 + 0.1 * rng.random()) for _ in range(n)]
    return contrast, pd


def f32(x):
    """What a float becomes after a trip through a 32-bit field."""
    import struct

    return struct.unpack(">f", struct.pack(">f", x))[0]


class TestCrc(unittest.TestCase):
    def test_same_crc_as_comms(self):
        for data in (b"", b"\x00", b"abc", bytes(range(50))):
            self.assertEqual(P.crc8(data), Comms._crc8(data))

    def test_matches_tylers_real_beacon(self):
        # from his Annex A4: the CRC covers everything after the 0xD0 and before the CRC byte
        beacon = bytes.fromhex("d0535441432020011ce84100000000ee")
        self.assertEqual(P.crc8(beacon[1:-1]), beacon[-1])


class TestDownlink(unittest.TestCase):
    def test_full_sweep_is_14_packets_all_small_enough(self):
        contrast, pd = make_sweep(151)
        packets = P.sweep_packets(7, 2_800_000_000, 1_000_000_000, contrast, pd)
        self.assertEqual(len(packets), 14)
        self.assertEqual(len(packets[0]), 15)
        self.assertTrue(all(len(p) + 1 <= 252 for p in packets))  # +1 for the 0xD0 Comms adds
        self.assertEqual(len(packets[1]), 6 + 8 * P.POINTS_PER_CHUNK)

    def test_round_trip_in_order(self):
        contrast, pd = make_sweep(151)
        a = P.SweepAssembler()
        for p in P.sweep_packets(7, 2_800_000_000, 1_000_000_000, contrast, pd):
            self.assertTrue(a.add(P.decode_downlink(p, has_header=False)))
        self.assertTrue(a.complete())
        pts = a.points()
        self.assertEqual(len(pts), 151)
        self.assertEqual(pts[0][0], 2_800_000_000)
        self.assertEqual(pts[150][0], 2_950_000_000)
        for (f, c, d), c0, d0 in zip(pts, contrast, pd):
            self.assertEqual(c, f32(c0))
            self.assertEqual(d, f32(d0))

    def test_on_air_header_is_accepted_and_required_by_default(self):
        contrast, pd = make_sweep(10)
        pkt = P.sweep_packets(1, 2_800_000_000, 1_000_000_000, contrast, pd)[1]
        self.assertIsNotNone(P.decode_downlink(bytes([P.HDR_TELEMETRY]) + pkt))
        self.assertIsNone(P.decode_downlink(pkt))  # no 0xD0: not a telemetry packet

    def test_any_order_with_duplicates_and_losses(self):
        contrast, pd = make_sweep(151)
        packets = P.sweep_packets(9, 2_800_000_000, 1_000_000_000, contrast, pd)
        a = P.SweepAssembler()
        self.assertIsNone(a.missing(), "unknown until the header arrives")
        arrived = [packets[5], packets[2], packets[2], packets[0], packets[13], packets[1]]
        news = [a.add(P.decode_downlink(p, has_header=False)) for p in arrived]
        self.assertEqual(news, [True, True, False, True, True, True])
        self.assertEqual(a.missing(), [3, 4, 6, 7, 8, 9, 10, 11, 12])
        self.assertFalse(a.complete())
        self.assertIsNone(a.points())
        self.assertEqual(a.have_mask(), 0b10000000100111)
        for i in a.missing():
            a.add(P.decode_downlink(packets[i], has_header=False))
        self.assertTrue(a.complete())
        self.assertEqual(len(a.points()), 151)

    def test_corrupt_packets_are_rejected(self):
        contrast, pd = make_sweep(20)
        for pkt in P.sweep_packets(3, 2_800_000_000, 1_000_000_000, contrast, pd):
            self.assertIsNotNone(P.decode_downlink(pkt, has_header=False))
            for i in range(len(pkt)):
                bad = bytearray(pkt)
                bad[i] ^= 0x01
                self.assertIsNone(P.decode_downlink(bytes(bad), has_header=False), "flip byte %d" % i)

    def test_truncated_and_foreign_packets_are_rejected(self):
        contrast, pd = make_sweep(20)
        pkt = P.sweep_packets(3, 2_800_000_000, 1_000_000_000, contrast, pd)[1]
        self.assertIsNone(P.decode_downlink(pkt[:-1], has_header=False))
        self.assertIsNone(P.decode_downlink(b"", has_header=False))
        beacon = bytes.fromhex("d0535441432020011ce84100000000ee")
        self.assertIsNone(P.decode_downlink(beacon), "a beacon is not a sweep packet")

    def test_missing_points_stay_nan(self):
        contrast, pd = make_sweep(30)
        contrast[4] = float("nan")
        pd[4] = float("nan")
        a = P.SweepAssembler()
        for p in P.sweep_packets(2, 2_800_000_000, 1_000_000_000, contrast, pd):
            a.add(P.decode_downlink(p, has_header=False))
        pts = a.points()
        self.assertTrue(math.isnan(pts[4][1]) and math.isnan(pts[4][2]))
        self.assertFalse(math.isnan(pts[5][1]))

    def test_the_fine_sweep_fits_a_u32_step(self):
        # 41 points, 0.09934 Hz = 99 mHz steps, around 2.87 GHz
        contrast, pd = make_sweep(41)
        a = P.SweepAssembler()
        for p in P.sweep_packets(4, 2_869_999_998, 99, contrast, pd):
            a.add(P.decode_downlink(p, has_header=False))
        pts = a.points()
        self.assertAlmostEqual(pts[1][0] - pts[0][0], 0.099, places=6)
        self.assertAlmostEqual(pts[40][0], 2_869_999_998 + 40 * 0.099, places=6)

    def test_other_sweep_id_is_ignored(self):
        contrast, pd = make_sweep(20)
        a = P.SweepAssembler()
        first = P.sweep_packets(5, 2_800_000_000, 1_000_000_000, contrast, pd)
        other = P.sweep_packets(6, 2_800_000_000, 1_000_000_000, contrast, pd)
        a.add(P.decode_downlink(first[0], has_header=False))
        self.assertFalse(a.add(P.decode_downlink(other[1], has_header=False)))
        self.assertEqual(a.have_mask(), 1)

    def test_too_big_a_sweep_is_refused(self):
        contrast, pd = make_sweep(15 * P.POINTS_PER_CHUNK + 1)
        with self.assertRaises(ValueError):
            P.sweep_packets(1, 0, 1, contrast, pd)
        contrast, pd = make_sweep(15 * P.POINTS_PER_CHUNK)  # exactly 16 packets: fine
        self.assertEqual(len(P.sweep_packets(1, 0, 1, contrast, pd)), 16)

    def test_sweep_id_wraps_at_16_bits(self):
        contrast, pd = make_sweep(5)
        pkt = P.sweep_packets(0x10001, 0, 1, contrast, pd)[0]
        self.assertEqual(P.decode_downlink(pkt, has_header=False)["sweep_id"], 1)


class TestUplinkAck(unittest.TestCase):
    def test_body_round_trip(self):
        body = P.sweep_ack_body(0x1234, 0b1010000000111)
        self.assertEqual(P.parse_sweep_ack(body + bytes([P.crc8(body)])), (0x1234, 0b1010000000111))

    def test_comms_accepts_it_and_hands_it_over_unchanged(self):
        """Through the real command path: AES, complement byte, CRC-8."""
        comms = Comms.CommsManager.__new__(Comms.CommsManager)
        comms._handled = []
        body = P.sweep_ack_body(77, 0x3FFF)
        packet = Comms._encrypt(body + bytes([Comms._crc8(body)]))
        plaintext = Comms._decrypt(packet)
        self.assertEqual((plaintext[1] ^ plaintext[-2]), 0xFF, "Comms' complement check")
        self.assertEqual(Comms._crc8(bytes(plaintext[:-1])), plaintext[-1], "Comms' CRC check")
        self.assertEqual(P.parse_sweep_ack(plaintext), (77, 0x3FFF))
        self.assertLessEqual(len(packet) + 1, 63, "fits one FSK uplink packet")

    def test_every_sweep_id_passes_the_complement_check(self):
        for sweep_id in (0, 1, 255, 256, 0x7FFF, 0xFFFF):
            body = P.sweep_ack_body(sweep_id, 0xFFFF)
            plaintext = body + bytes([P.crc8(body)])
            self.assertEqual(plaintext[1] ^ plaintext[-2], 0xFF)
            self.assertEqual(P.parse_sweep_ack(plaintext)[0], sweep_id)

    def test_other_commands_are_not_acks(self):
        self.assertIsNone(P.parse_sweep_ack(bytes([0x01, 1, 2, 3, 4, 5, 6])))
        self.assertIsNone(P.parse_sweep_ack(b""))
        self.assertIsNone(P.parse_sweep_ack(bytes([P.CMD_SWEEP_ACK, 1, 2])))

    def test_ack_mask_from_the_assembler_asks_only_for_what_is_missing(self):
        contrast, pd = make_sweep(151)
        packets = P.sweep_packets(12, 2_800_000_000, 1_000_000_000, contrast, pd)
        a = P.SweepAssembler()
        for i in (0, 1, 2, 4, 5, 13):
            a.add(P.decode_downlink(packets[i], has_header=False))
        sweep_id, mask = P.parse_sweep_ack(
            P.sweep_ack_body(12, a.have_mask()) + b"\x00"
        )
        self.assertEqual([i for i in range(14) if not (mask >> i) & 1], [3, 6, 7, 8, 9, 10, 11, 12])


if __name__ == "__main__":
    unittest.main()
