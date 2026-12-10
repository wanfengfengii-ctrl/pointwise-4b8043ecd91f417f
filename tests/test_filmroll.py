import os
import tempfile
import unittest

import filmroll


def frame(dark3, light3):
    dark = bytearray(32768)
    light = bytearray(32768)
    dark[:3] = bytes(dark3)
    light[:3] = bytes(light3)
    return bytes(dark), bytes(light)


SAMPLE_1 = ([3, 5, 254], [8, 4, 255])
SAMPLE_2 = ([10, 1, 250], [15, 6, 0])


class TempDirs(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def ports(self, *names):
        return {n: os.path.join(self.dir, n) for n in names}


class SampleTest(TempDirs):
    def test_samples_on_two_reels(self):
        ports = self.ports("A", "B")
        with filmroll.open(ports) as roll:
            t1 = roll.capture(*frame(*SAMPLE_1))
            t2 = roll.capture(*frame(*SAMPLE_2))
            self.assertLessEqual(len(t1), 64)
            self.assertLessEqual(len(t2), 64)
            d, l, c = roll.review(t1, 5)
            self.assertEqual(c, 1)
            self.assertEqual((d[:3], l[:3]),
                             (bytes(SAMPLE_1[0]), bytes(SAMPLE_1[1])))
            d, l, c = roll.review(t2, 5)
            self.assertEqual(c, 2)
            self.assertEqual((d[:3], l[:3]),
                             (bytes(SAMPLE_2[0]), bytes(SAMPLE_2[1])))

    def test_three_reels(self):
        ports = self.ports("A", "B", "C")
        with filmroll.open(ports) as roll:
            tickets = [roll.capture(*frame(*SAMPLE_1)),
                       roll.capture(*frame(*SAMPLE_2))]
        for pair in (("A", "B"), ("B", "C"), ("A", "C"), ("A", "B", "C")):
            with filmroll.open(self.ports(*pair)) as roll:
                for t, want in zip(tickets, (1, 2)):
                    self.assertEqual(roll.review(t, 5)[2], want)

    def test_bad_rows_raise(self):
        with filmroll.open(self.ports("A", "B")) as roll:
            with self.assertRaises(ValueError):
                roll.capture(b"\x00" * 3, b"\x00" * 32768)
            with self.assertRaises(ValueError):
                roll.capture(b"\x00" * 32768, b"\x00" * 3)
            # The failed captures must not have spoiled a good one.
            t = roll.capture(*frame(*SAMPLE_1))
            self.assertEqual(roll.review(t, 5)[2], 1)

    def test_threshold_validation(self):
        with filmroll.open(self.ports("A", "B")) as roll:
            t = roll.capture(*frame(*SAMPLE_1))
            for bad in (0, 256, -1, True, "5"):
                with self.assertRaises(ValueError):
                    roll.review(t, bad)
            with self.assertRaises(ValueError):
                roll.review(b"nope", 5)

    def test_cross_pair_after_close(self):
        ab = self.ports("A", "B")
        with filmroll.open(ab) as roll:
            t = roll.capture(*frame(*SAMPLE_2))
        # C was never written, yet B+C must serve the ticket.
        with filmroll.open(self.ports("B", "C")) as roll:
            self.assertEqual(roll.review(t, 5)[2], 2)


class PortContractTest(TempDirs):
    def test_port_semantics(self):
        p = filmroll.Port(os.path.join(self.dir, "P"))
        self.assertEqual(p.names(), [])
        with self.assertRaises(FileNotFoundError):
            p.read("missing", 0, 10)
        p.write("f", 0, b"abcdef")
        self.assertEqual(p.read("f", 2, 3), b"cde")
        self.assertEqual(p.read("f", 4, 100), b"ef")
        p.write("f", 2, b"XY")
        self.assertEqual(p.read("f", 0, 10), b"abXYef")
        p.truncate("f", 3)
        self.assertEqual(p.read("f", 0, 10), b"abX")
        p.remove("f")
        with self.assertRaises(FileNotFoundError):
            p.read("f", 0, 1)


if __name__ == "__main__":
    unittest.main()


class ScriptedPort:
    """Port wrapper that hard-stops after a fixed number of written bytes."""

    def __init__(self, inner, budget):
        self.inner = inner
        self.budget = budget

    def names(self):
        return self.inner.names()

    def read(self, name, offset, size):
        return self.inner.read(name, offset, size)

    def write(self, name, offset, data):
        if self.budget[0] <= 0:
            raise SystemExit("hard stop")
        take = min(self.budget[0], len(data))
        self.inner.write(name, offset, bytes(data[:take]))
        self.budget[0] -= take
        if take < len(data):
            raise SystemExit("hard stop")

    def truncate(self, name, size):
        return self.inner.truncate(name, size)

    def remove(self, name):
        return self.inner.remove(name)


class CrashTest(TempDirs):
    def _signed(self, count, pairs, dirs, originals_out, tickets_out):
        rng = __import__("random").Random(417)
        for i in range(count):
            dark, light = rng.randbytes(32768), rng.randbytes(32768)
            originals_out.append((dark, light))
            ports = {v: dirs[v] for v in pairs[i % 3]}
            with filmroll.open(ports) as roll:
                tickets_out.append(roll.capture(dark, light))
                self.assertEqual(roll.review(tickets_out[-1], 5)[:2],
                                 (dark, light))

    def _check_all_pairs(self, dirs, terminal_pairs, tickets, originals):
        for pair in terminal_pairs:
            with filmroll.open({v: dirs[v] for v in pair}) as roll:
                for t, (dark, light) in zip(tickets, originals):
                    got = roll.review(t, 5)
                    self.assertEqual((got[0], got[1]), (dark, light))

    @staticmethod
    def _crash_after(fn, dirs, limit):
        budget = [limit]
        ports = {v: ScriptedPort(filmroll.Port(dirs[v]), budget) for v in "ABC"}
        try:
            fn(ports)
        except SystemExit:
            pass

    def test_compact_hard_stop_prefixes(self):
        dirs = {v: os.path.join(self.dir, v) for v in "ABC"}
        pairs = [("A", "B"), ("B", "C"), ("A", "C")]
        tickets, originals = [], []
        self._signed(6, pairs, dirs, originals, tickets)
        for limit in (0, 100, 30000, 100000, 200000, 400000):
            with filmroll.open({v: dirs[v] for v in "ABC"}) as roll:
                try:
                    self._crash_after(lambda ports: roll.compact(),
                                      dirs, limit)
                finally:
                    pass
            # Every ticket must still read on any two reels.
            self._check_all_pairs(dirs, (("A", "B"), ("B", "C"), ("A", "C")),
                                  tickets, originals)
            # A subsequent complete compaction must also succeed.
            with filmroll.open({v: dirs[v] for v in "ABC"}) as roll:
                roll.compact()
            self._check_all_pairs(dirs, (("A", "B"), ("B", "C"), ("A", "C")),
                                  tickets, originals)


if __name__ == "__main__":
    unittest.main()
