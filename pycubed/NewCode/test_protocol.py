"""
Desktop tests for protocol.py (the science-data messages).

Run from this directory:   python3 test_protocol.py

The design rule these tests protect: there are no acknowledgements, so every packet must be usable on
its own, and the ground must be able to merge packets caught by different stations, in any order,
with duplicates, from several sweeps at once.
"""

import math
import random
import struct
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

START = 2_800_000_000
B = 3  # boot counter used by the tests
STEP = 1_000_000_000  # 1 MHz in millihertz


def make_sweep(n=151, seed=1):
    rng = random.Random(seed)
    contrast = [1.0 - 0.1 * rng.random() for _ in range(n)]
    pd = [2.3e-7 * (0.9 + 0.1 * rng.random()) for _ in range(n)]
    return contrast, pd


def f32(x):
    """What a float becomes after a trip through a 32-bit field."""
    return struct.unpack(">f", struct.pack(">f", x))[0]


def decode(pkt):
    return P.decode_downlink(pkt, has_header=False)


class TestCrc(unittest.TestCase):
    def test_same_crc_as_comms(self):
        for data in (b"", b"\x00", b"abc", bytes(range(50))):
            self.assertEqual(P.crc8(data), Comms._crc8(data))

    def test_matches_tylers_real_beacon(self):
        # from his Annex A4: the CRC covers everything after the 0xD0 and before the CRC byte
        beacon = bytes.fromhex("d0535441432020011ce84100000000ee")
        self.assertEqual(P.crc8(beacon[1:-1]), beacon[-1])


class TestPackets(unittest.TestCase):
    def test_full_sweep_is_13_packets_each_fits_one_lora_packet(self):
        contrast, pd = make_sweep(151)
        packets = P.sweep_packets(B, 1000, START, STEP, contrast, pd)
        self.assertEqual(len(packets), 13)
        self.assertEqual(len(packets), P.n_chunks_for(151))
        self.assertEqual(len(packets[0]), 20 + 8 * P.POINTS_PER_CHUNK)
        self.assertEqual(len(packets[-1]), 20 + 8 * (151 - 12 * 12))
        self.assertTrue(all(len(p) + 1 <= 252 for p in packets))  # +1 for the 0xD0 Comms adds

    def test_round_trip_in_order(self):
        contrast, pd = make_sweep(151)
        c = P.SweepCollector()
        news = [c.add(decode(p)) for p in P.sweep_packets(B, 1000, START, STEP, contrast, pd)]
        self.assertEqual(sum(news), 151)
        self.assertTrue(c.complete((B, 1000)))
        pts = c.points((B, 1000))
        self.assertEqual(len(pts), 151)
        self.assertEqual(pts[0][0], START)
        self.assertEqual(pts[150][0], 2_950_000_000)
        for (f, ct, d), c0, d0 in zip(pts, contrast, pd):
            self.assertEqual(ct, f32(c0))
            self.assertEqual(d, f32(d0))

    def test_on_air_header_is_accepted_and_required_by_default(self):
        contrast, pd = make_sweep(10)
        pkt = P.sweep_packets(B, 1, START, STEP, contrast, pd)[0]
        self.assertIsNotNone(P.decode_downlink(bytes([P.HDR_TELEMETRY]) + pkt))
        self.assertIsNone(P.decode_downlink(pkt))  # no 0xD0: not a telemetry packet

    def test_build_one_chunk_from_a_slice_matches_the_full_build(self):
        contrast, pd = make_sweep(151)
        full = P.sweep_packets(B, 5, START, STEP, contrast, pd)
        one = P.sweep_chunk(B, 5, START, STEP, 151, 48, contrast[48:60], pd[48:60])
        self.assertEqual(one, full[4])  # what the FSM will do, one SD slice at a time

    def test_missing_points_stay_nan(self):
        contrast, pd = make_sweep(30)
        contrast[4] = float("nan")
        pd[4] = float("nan")
        c = P.SweepCollector()
        for p in P.sweep_packets(B, 2, START, STEP, contrast, pd):
            c.add(decode(p))
        pts = c.points((B, 2))
        self.assertTrue(math.isnan(pts[4][1]) and math.isnan(pts[4][2]))
        self.assertFalse(math.isnan(pts[5][1]))

    def test_the_fine_sweep_fits(self):
        # 41 points, 99 mHz steps, around 2.87 GHz
        contrast, pd = make_sweep(41)
        c = P.SweepCollector()
        for p in P.sweep_packets(B, 4, 2_869_999_998, 99, contrast, pd):
            c.add(decode(p))
        pts = c.points((B, 4))
        self.assertAlmostEqual(pts[1][0] - pts[0][0], 0.099, places=6)
        self.assertAlmostEqual(pts[40][0], 2_869_999_998 + 40 * 0.099, places=6)

    def test_bad_arguments_are_refused(self):
        with self.assertRaises(ValueError):
            P.sweep_chunk(B, 1, START, STEP, 5, 0, [1.0, 1.0], [1.0])  # lengths differ
        with self.assertRaises(ValueError):
            P.sweep_chunk(B, 1, START, STEP, 5, 0, [], [])  # empty


class TestEveryPacketStandsAlone(unittest.TestCase):
    def test_one_packet_gives_usable_points_with_their_frequencies(self):
        contrast, pd = make_sweep(151)
        pkt = P.sweep_packets(B, 1000, START, STEP, contrast, pd)[5]  # points 60..71
        c = P.SweepCollector()
        self.assertEqual(c.add(decode(pkt)), 12)
        self.assertFalse(c.complete((B, 1000)))
        self.assertIsNone(c.points((B, 1000)))
        pts = c.points((B, 1000), only_complete=False)
        self.assertEqual([p[0] for p in pts], [START + i * 1_000_000 for i in range(60, 72)])
        self.assertEqual(pts[0][1], f32(contrast[60]))

    def test_two_stations_that_each_caught_part_of_it_merge(self):
        contrast, pd = make_sweep(151)
        packets = P.sweep_packets(B, 1000, START, STEP, contrast, pd)
        station_a = packets[0::2]
        station_b = packets[1::2] + [packets[3]]  # b also caught one that a has: a duplicate
        c = P.SweepCollector()
        for p in station_a:
            c.add(decode(p))
        self.assertFalse(c.complete((B, 1000)))
        news = [c.add(decode(p)) for p in station_b]
        self.assertEqual(news[-1], 0, "a duplicate adds nothing")
        self.assertTrue(c.complete((B, 1000)))
        self.assertEqual(len(c.points((B, 1000))), 151)

    def test_any_order_with_losses_and_repeats_of_the_carousel(self):
        contrast, pd = make_sweep(151)
        packets = P.sweep_packets(B, 1000, START, STEP, contrast, pd)
        rng = random.Random(7)
        c = P.SweepCollector()
        rounds = 0
        while not c.complete((B, 1000)):
            rounds += 1
            for p in rng.sample(packets, len(packets)):  # one carousel pass, shuffled
                if rng.random() < 0.7:  # 70% of packets lost on the way down
                    continue
                c.add(decode(p))
            self.assertLess(rounds, 200)
        self.assertEqual(len(c.points((B, 1000))), 151)

    def test_several_sweeps_interleaved_are_kept_apart(self):
        a_c, a_p = make_sweep(151, seed=1)
        b_c, b_p = make_sweep(41, seed=2)
        pa = P.sweep_packets(B, 1000, START, STEP, a_c, a_p)
        pb = P.sweep_packets(B, 2000, 2_869_999_998, 99, b_c, b_p)
        mixed = [x for pair in zip(pa, pb) for x in pair] + pa[len(pb):] + pb[len(pa):]
        c = P.SweepCollector()
        for p in mixed:
            c.add(decode(p))
        self.assertTrue(c.complete((B, 1000)) and c.complete((B, 2000)))
        self.assertEqual(len(c.points((B, 1000))), 151)
        self.assertEqual(len(c.points((B, 2000))), 41)
        self.assertEqual(c.points((B, 1000))[0][0], START)
        self.assertAlmostEqual(c.points((B, 2000))[0][0], 2_869_999_998)

    def test_the_same_t0_after_a_reset_is_a_different_sweep(self):
        """Mission time can step back after a reset; the boot counter keeps the two sweeps apart."""
        a_c, a_p = make_sweep(30, seed=1)
        b_c, b_p = make_sweep(30, seed=2)
        c = P.SweepCollector()
        for p in P.sweep_packets(3, 100, START, STEP, a_c, a_p) + P.sweep_packets(4, 100, START, STEP, b_c, b_p):
            c.add(decode(p))
        self.assertEqual(c.complete_keys(), [(3, 100), (4, 100)])
        self.assertEqual(c.points((3, 100))[0][1], f32(a_c[0]))
        self.assertEqual(c.points((4, 100))[0][1], f32(b_c[0]))

    def test_chunks_cut_in_different_places_still_merge(self):
        contrast, pd = make_sweep(30)
        c = P.SweepCollector()
        c.add(decode(P.sweep_chunk(B, 9, START, STEP, 30, 0, contrast[0:17], pd[0:17])))
        c.add(decode(P.sweep_chunk(B, 9, START, STEP, 30, 10, contrast[10:30], pd[10:30])))  # overlaps 10..16
        self.assertTrue(c.complete((B, 9)))
        for (f, ct, d), c0 in zip(c.points((B, 9)), contrast):
            self.assertEqual(ct, f32(c0))

    def test_same_t0_with_a_different_description_is_not_mixed_in(self):
        contrast, pd = make_sweep(30)
        c = P.SweepCollector()
        c.add(decode(P.sweep_chunk(B, 9, START, STEP, 30, 0, contrast[:12], pd[:12])))
        added = c.add(decode(P.sweep_chunk(B, 9, START + 5, STEP, 30, 12, contrast[12:24], pd[12:24])))
        self.assertEqual(added, 0)
        self.assertEqual(len(c.missing((B, 9))), 18)

    def test_unknown_sweep_and_non_packets(self):
        c = P.SweepCollector()
        self.assertIsNone(c.missing((B, 1)))
        self.assertIsNone(c.points((B, 1)))
        self.assertEqual(c.add(None), 0)
        self.assertEqual(c.add({"kind": "something else"}), 0)


class TestDelivered(unittest.TestCase):
    KEYS = [(3, 1000), (3, 2500), (4, 17)]

    def test_body_round_trip(self):
        for keys in ([(0, 0)], [(255, 0xFFFFFFFF)], self.KEYS, [(i, i * 1000) for i in range(8)]):
            body = P.delivered_body(keys)
            self.assertEqual(P.parse_delivered(body + bytes([P.crc8(body)])), keys)

    def test_comms_accepts_it_through_the_real_command_path(self):
        """AES, complement byte and CRC-8 exactly as Comms._handle_command checks them."""
        for keys in (self.KEYS, [(i, 1_000_000 + i) for i in range(P.MAX_DELIVERED)]):
            body = P.delivered_body(keys)
            packet = Comms._encrypt(body + bytes([Comms._crc8(body)]))
            plaintext = Comms._decrypt(packet)
            self.assertEqual((plaintext[1] ^ plaintext[-2]), 0xFF, "Comms' complement check")
            self.assertEqual(Comms._crc8(bytes(plaintext[:-1])), plaintext[-1], "Comms' CRC check")
            self.assertEqual(P.parse_delivered(plaintext), keys)
            self.assertLessEqual(len(packet) + 1, 63, "fits one FSK uplink packet")

    def test_the_limit_is_enforced(self):
        with self.assertRaises(ValueError):
            P.delivered_body([])
        with self.assertRaises(ValueError):
            P.delivered_body([(0, i) for i in range(P.MAX_DELIVERED + 1)])

    def test_malformed_commands_are_not_accepted(self):
        good = P.delivered_body(self.KEYS)
        good = good + bytes([P.crc8(good)])
        self.assertIsNotNone(P.parse_delivered(good))
        self.assertIsNone(P.parse_delivered(good[:-1]), "length does not match the count")
        self.assertIsNone(P.parse_delivered(good + b"\x00"))
        self.assertIsNone(P.parse_delivered(bytes([0x01]) + good[1:]), "another command")
        self.assertIsNone(P.parse_delivered(b""))
        self.assertIsNone(P.parse_delivered(bytes([P.CMD_DELIVERED, 0, 255, 0])), "count 0")
        self.assertIsNone(P.parse_delivered(bytes([P.CMD_DELIVERED, 9]) + bytes(47)), "count over the limit")

    def test_ground_names_only_sweeps_it_has_complete(self):
        """The case a cumulative ack gets wrong: an older sweep nothing was heard of."""
        old_c, old_p = make_sweep(151, seed=1)
        new_c, new_p = make_sweep(151, seed=2)
        coll = P.SweepCollector()
        for p in P.sweep_packets(B, 1000, START, STEP, new_c, new_p):  # only the NEWER sweep is heard
            coll.add(decode(p))
        # the older sweep (B, 500) was never heard, so it must not be named
        self.assertEqual(coll.complete_keys(), [(B, 1000)])
        for p in P.sweep_packets(B, 500, START, STEP, old_c, old_p)[:5]:  # part of the older one
            coll.add(decode(p))
        self.assertEqual(coll.complete_keys(), [(B, 1000)], "a partly heard sweep is not complete")


class TestBadPacketsAreRejected(unittest.TestCase):
    def test_any_single_flipped_byte_is_rejected(self):
        contrast, pd = make_sweep(20)
        for pkt in P.sweep_packets(B, 3, START, STEP, contrast, pd):
            self.assertIsNotNone(decode(pkt))
            for i in range(len(pkt)):
                bad = bytearray(pkt)
                bad[i] ^= 0x01
                self.assertIsNone(decode(bytes(bad)), "flip byte %d" % i)

    def test_truncated_foreign_and_empty(self):
        contrast, pd = make_sweep(20)
        pkt = P.sweep_packets(B, 3, START, STEP, contrast, pd)[0]
        self.assertIsNone(decode(pkt[:-1]))
        self.assertIsNone(decode(b""))
        self.assertIsNone(decode(pkt + b"\x00"))
        beacon = bytes.fromhex("d0535441432020011ce84100000000ee")
        self.assertIsNone(P.decode_downlink(beacon), "a beacon is not a sweep packet")

    def test_a_correctly_sealed_but_impossible_packet_is_rejected(self):
        # points that run past the end of the sweep
        body = struct.pack(">BBIIIHHB", P.TYPE_SWEEP_CHUNK, B, 1, START, STEP, 10, 8, 4) + struct.pack(">ff", 1.0, 1.0) * 4
        self.assertIsNone(decode(body + bytes([P.crc8(body)])))
        # count says 3, bytes for 2
        body = struct.pack(">BBIIIHHB", P.TYPE_SWEEP_CHUNK, B, 1, START, STEP, 10, 0, 3) + struct.pack(">ff", 1.0, 1.0) * 2
        self.assertIsNone(decode(body + bytes([P.crc8(body)])))
        # count 0
        body = struct.pack(">BBIIIHHB", P.TYPE_SWEEP_CHUNK, B, 1, START, STEP, 10, 0, 0)
        self.assertIsNone(decode(body + bytes([P.crc8(body)])))


if __name__ == "__main__":
    unittest.main()
