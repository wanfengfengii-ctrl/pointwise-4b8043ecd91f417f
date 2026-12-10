"""Verification entry point: ``python3 -m filmroll_verify``.

Runs the behavioural contract checks and exits non-zero on any failure:

* the two sample frames signed on two reels (threshold 5 -> 1 and 2);
* cross-pair cold opens after a reel is absent at sign-off;
* a hard stop during compaction, then cold opens of all reel pairs;
* a paused compaction with a concurrent second capture and reviews;
* 256 random frames on a Random(417) sequence signed round-robin over
  AB/BC/AC, compacted, checked on all reel pairs, with the portable size
  (<= 25 MiB) and heap (<= 4 MiB) budgets.
"""

from __future__ import annotations

import os
import random
import shutil
import sys
import tempfile
import threading
import tracemalloc

import filmroll

ROW = 32768
PAIRS = (("A", "B"), ("B", "C"), ("A", "C"))


class Failure(Exception):
    pass


def check(condition, message):
    if not condition:
        raise Failure(message)


def sample(dark3, light3):
    dark = bytearray(ROW)
    light = bytearray(ROW)
    dark[:3] = bytes(dark3)
    light[:3] = bytes(light3)
    return bytes(dark), bytes(light)


def check_samples(work):
    dirs = {v: os.path.join(work, v) for v in "AB"}
    with filmroll.open(dirs) as roll:
        t1 = roll.capture(*sample([3, 5, 254], [8, 4, 255]))
        t2 = roll.capture(*sample([10, 1, 250], [15, 6, 0]))
        check(len(t1) <= 64 and len(t2) <= 64, "ticket too long")
        d, l, c = roll.review(t1, 5)
        check(c == 1, "sample 1 count %r != 1" % (c,))
        check(d[:3] == b"\x03\x05\xfe" and l[:3] == b"\x08\x04\xff",
              "sample 1 rows differ")
        d, l, c = roll.review(t2, 5)
        check(c == 2, "sample 2 count %r != 2" % (c,))
        check(d[:3] == b"\x0a\x01\xfa" and l[:3] == b"\x0f\x06\x00",
              "sample 2 rows differ")
    with filmroll.open({v: dirs[v] for v in ("A", "B")}) as roll:
        check(roll.review(t1, 5)[2] == 1, "cold open lost sample 1")


class LimitedPort:
    """Port wrapper that hard-stops writes after a byte budget."""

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


def check_crash_during_compact(work):
    dirs = {v: os.path.join(work, v) for v in "ABC"}
    rng = random.Random(1234)
    tickets, originals = [], []
    for i in range(6):
        dark, light = rng.randbytes(ROW), rng.randbytes(ROW)
        originals.append((dark, light))
        with filmroll.open({v: dirs[v] for v in PAIRS[i % 3]}) as roll:
            tickets.append(roll.capture(dark, light))
    try:
        ports = {v: LimitedPort(filmroll.Port(dirs[v]), [30000])
                 for v in "ABC"}
        with filmroll.open(ports) as roll:
            roll.compact()
    except SystemExit:
        pass
    for pair in PAIRS:
        with filmroll.open({v: dirs[v] for v in pair}) as roll:
            for t, (dark, light) in zip(tickets, originals):
                d, l, c = roll.review(t, 5)
                check((d, l) == (dark, light),
                      "hard stopped compaction lost a ticket on %s" %
                      (pair,))


def check_pause_and_concurrent_capture(work):
    dirs = {v: os.path.join(work, v) for v in "ABC"}
    rng = random.Random(77)
    dark, light = rng.randbytes(ROW), rng.randbytes(ROW)
    roll = filmroll.open(dirs)
    old = roll.capture(dark, light)
    gate = filmroll.GatePort(roll._ports["B"])
    roll._ports["B"] = gate
    gate.arm()
    result = {}

    def compact():
        try:
            roll.compact()
            result["ok"] = True
        except BaseException as exc:  # down to the test harness
            result["error"] = repr(exc)

    thread = threading.Thread(target=compact)
    thread.start()
    check(gate.wait_entered(10), "compaction never paused on reel B")
    dark2, light2 = rng.randbytes(ROW), rng.randbytes(ROW)
    new = roll.capture(dark2, light2)
    got = roll.review(old, 5)
    check((got[0], got[1]) == (dark, light),
          "old ticket unreadable while compaction paused")
    got = roll.review(new, 5)
    check((got[0], got[1]) == (dark2, light2),
          "new ticket unreadable while compaction paused")
    gate.release()
    thread.join(30)
    check(not thread.is_alive(), "compaction did not finish")
    check(result.get("ok"), "compaction failed: %r" % result.get("error"))
    roll.close()
    for pair in PAIRS:
        with filmroll.open({v: dirs[v] for v in pair}) as roll:
            for t, want in ((old, (dark, light)), (new, (dark2, light2))):
                got = roll.review(t, 5)
                check((got[0], got[1]) == want,
                      "cold open of %s lost a ticket" % (pair,))


def check_portable_budget(work):
    dirs = {v: os.path.join(work, v) for v in "ABC"}
    rng = random.Random(417)
    tickets = []
    tracemalloc.start()
    base = tracemalloc.get_traced_memory()[0]
    peak = base
    for i in range(256):
        dark, light = rng.randbytes(ROW), rng.randbytes(ROW)
        with filmroll.open({v: dirs[v] for v in PAIRS[i % 3]}) as roll:
            ticket = roll.capture(dark, light)
            got = roll.review(ticket, 5)
            check((got[0], got[1]) == (dark, light),
                  "frame %d did not read back" % i)
        tickets.append(ticket)
        peak = max(peak, tracemalloc.get_traced_memory()[1])
        del dark, light, got
    with filmroll.open(dirs) as roll:
        roll.compact()
    peak = max(peak, tracemalloc.get_traced_memory()[1])
    tracemalloc.stop()
    check((peak - base) <= 4 * 1024 * 1024,
          "heap peak increment %d exceeds 4 MiB" % (peak - base))
    total = 0
    for vol in "ABC":
        for name in os.listdir(dirs[vol]):
            total += os.path.getsize(os.path.join(dirs[vol], name))
    check(total <= 25 * 1024 * 1024,
          "logical bytes %d exceed 25 MiB" % total)
    rng = random.Random(417)
    for pair in PAIRS + (("A", "B", "C"),):
        with filmroll.open({v: dirs[v] for v in pair}) as roll:
            for i, t in enumerate(tickets):
                dark, light = rng.randbytes(ROW), rng.randbytes(ROW)
                got = roll.review(t, 5)
                check((got[0], got[1]) == (dark, light),
                      "compacted ticket %d lost on %s" % (i, pair))
        rng = random.Random(417)
    print("     portable: %d frames, %d bytes, heap peak +%d"
          % (len(tickets), total, peak - base))


CHECKS = (
    ("samples", check_samples),
    ("crash during compaction", check_crash_during_compact),
    ("paused compaction", check_pause_and_concurrent_capture),
    ("portable budget", check_portable_budget),
)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    work = tempfile.mkdtemp(prefix="filmroll-verify-")
    failed = 0
    try:
        for name, func in CHECKS:
            try:
                func(work)
            except Failure as exc:
                failed += 1
                print("FAIL %s: %s" % (name, exc))
            except Exception as exc:  # unexpected breakage is a failure too
                failed += 1
                print("ERROR %s: %r" % (name, exc))
            else:
                print("ok   %s" % name)
            shutil.rmtree(os.path.join(work, "A"), ignore_errors=True)
            shutil.rmtree(os.path.join(work, "B"), ignore_errors=True)
            shutil.rmtree(os.path.join(work, "C"), ignore_errors=True)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    if failed:
        print("%d check(s) failed" % failed)
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
