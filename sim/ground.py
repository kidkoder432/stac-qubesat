"""
A simulated ground segment for the science downlink (see pycubed/NewCode/protocol.py).

Each Station hears only a fraction of the satellite's packets, chosen at random per packet, like a
volunteer TinyGS station that has the satellite overhead for a few minutes a day. The Ground merges what
every station caught, which is what the real ground software has to do. There is no uplink here except
`World.ground_delivered`, which names the sweeps the ground holds complete.
"""

import random

import protocol as P


class Station:
    def __init__(self, name, hear, seed):
        self.name = name
        self.hear = hear  # probability that a packet is heard
        self.rng = random.Random(seed)
        self.heard = 0
        self.missed = 0

    def listen(self, packet):
        """The decoded packet if this station heard it, else None."""
        if self.rng.random() >= self.hear:
            self.missed += 1
            return None
        self.heard += 1
        return P.decode_downlink(packet)


class Ground:
    def __init__(self):
        self.stations = []
        self.merged = P.SweepCollector()  # everything any station caught
        self.packets_on_air = 0

    def add_station(self, hear, seed=None):
        st = Station("station%d" % (len(self.stations) + 1), hear, seed if seed is not None else len(self.stations) + 1)
        self.stations.append(st)
        return st

    def listen(self, packet):
        """One packet goes out on air. Returns how many NEW points the ground got from it."""
        self.packets_on_air += 1
        new = 0
        for st in self.stations:
            decoded = st.listen(packet)
            if decoded is not None:
                new += self.merged.add(decoded)
        return new

    def summary(self):
        """[(key, points held, points in the sweep, complete)], oldest first."""
        rows = []
        for key in sorted(self.merged.sweeps):
            sw = self.merged.sweeps[key]
            rows.append((key, len(sw["pts"]), sw["n_points"], self.merged.complete(key)))
        return rows
