"""Demo entry point: ``python3 -m filmroll_demo``.

The demo stages the failure scenario required by the task:

1. a parent process starts a worker child on three file-backed reels;
2. the worker signs the first sample frame, then a *gate port* on reel A
   holds the first persistent write of a compaction;
3. while compaction is still held, a second thread signs the second sample
   frame and reviews both tickets;
4. the child is hard-stopped (``os._exit``) with the compaction paused;
5. the parent cold-opens the roll on the two reels that remain reachable and
   reads both tickets back, printing the actual reel names, a summary of
   each original row and the threshold count.

Exit status is non-zero when any read-back differs from the signed row.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading

import filmroll

PAIR = ("B", "C")
THRESHOLD = 5
SAMPLES = (
    ([3, 5, 254], [8, 4, 255]),
    ([10, 1, 250], [15, 6, 0]),
)


def sample(index):
    dark3, light3 = SAMPLES[index]
    dark = bytearray(32768)
    light = bytearray(32768)
    dark[:3] = bytes(dark3)
    light[:3] = bytes(light3)
    return bytes(dark), bytes(light)


def summary(row):
    """Compact digest: length, first three bytes and a short SHA-256."""
    return "len=%d first3=%s sha256=%s" % (
        len(row),
        " ".join(str(b) for b in row[:3]),
        hashlib.sha256(row).hexdigest()[:16],
    )


def worker(paths):
    """Child: sign, pause a compaction, sign again, then hard-stop."""
    state_path = paths.pop("__state__")
    roll = filmroll.open(paths)
    ticket1 = roll.capture(*sample(0))
    gate = filmroll.GatePort(roll._ports["A"])
    roll._ports["A"] = gate
    gate.arm()
    result = {}

    def do_compact():
        try:
            roll.compact()
            result["finished"] = True
        except BaseException as exc:
            result["error"] = repr(exc)

    compactor = threading.Thread(target=do_compact)
    compactor.start()
    if not gate.wait_entered(20):
        raise RuntimeError("compaction never paused on reel A")

    signed = {}

    def second_thread():
        # "Another thread": sign the second sample while compaction is held.
        ticket2 = roll.capture(*sample(1))
        signed["ticket2"] = ticket2
        signed["first"] = roll.review(ticket1, THRESHOLD)[2]
        signed["second"] = roll.review(ticket2, THRESHOLD)[2]

    signer = threading.Thread(target=second_thread)
    signer.start()
    signer.join()
    ticket2 = signed["ticket2"]
    dark1, light1 = sample(0)
    dark2, light2 = sample(1)
    state = {
        "tickets": [ticket1.hex(), ticket2.hex()],
        "originals": [[summary(dark1), summary(light1)],
                      [summary(dark2), summary(light2)]],
        "visible": [signed["first"], signed["second"]],
    }
    with open(state_path, "w") as fh:
        json.dump(state, fh)
    # Hard stop: the compaction thread is still blocked inside reel A.
    os._exit(7)


def parent():
    work = tempfile.mkdtemp(prefix="filmroll-demo-")
    paths = {v: os.path.join(work, v) for v in "ABC"}
    state_path = os.path.join(work, "state.json")
    child = dict(paths)
    child["__state__"] = state_path
    proc = subprocess.run(
        [sys.executable, "-m", "filmroll_demo", "worker", json.dumps(child)],
        env=dict(os.environ),
    )
    print("worker hard-stopped with exit status %d" % proc.returncode)
    if not os.path.exists(state_path):
        print("worker produced no state; cannot continue")
        return 1
    with open(state_path) as fh:
        state = json.load(fh)
    print("cold open on reels: %s" % "+".join(PAIR))
    bad = 0
    with filmroll.open({v: paths[v] for v in PAIR}) as roll:
        print("actual reels present: %s" % ", ".join(roll.volumes()))
        for index, (hex_ticket, originals) in enumerate(
                zip(state["tickets"], state["originals"])):
            ticket = bytes.fromhex(hex_ticket)
            dark, light, count = roll.review(ticket, THRESHOLD)
            print("ticket %d: %d bytes (reviewed before the stop: count %d)"
                  % (index + 1, len(ticket), state["visible"][index]))
            print("  dark  %s" % summary(dark))
            print("  light %s" % summary(light))
            print("  expected dark  %s" % originals[0])
            print("  expected light %s" % originals[1])
            print("  count over %d: %d" % (THRESHOLD, count))
            if summary(dark) != originals[0] or summary(light) != originals[1]:
                bad += 1
    shutil.rmtree(work, ignore_errors=True)
    if bad:
        print("%d ticket(s) failed to read back" % bad)
        return 1
    print("both tickets read back intact")
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "worker":
        worker(json.loads(argv[1]))
        return 0
    return parent()


if __name__ == "__main__":
    sys.exit(main())
