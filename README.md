# filmroll

Portable, crash-tolerant storage for signed film frames on two or three
independent disk reels.

```python
import filmroll

roll = filmroll.open({"A": "/disks/A", "B": "/disks/B"})
ticket = roll.capture(dark, light)        # two rows of 32768 bytes
dark, light, count = roll.review(ticket, 5)
roll.close()
```

## Interface

* `filmroll.open(ports)` — open a roll over a mapping of reel name (`"A"`,
  `"B"`, `"C"`) to a port.  Any two or all three reels may be present; an
  existing roll is opened as-is, an empty reel is usable immediately.
* `Roll.capture(dark, light)` — sign one frame; returns a ticket of at most
  64 bytes (ten bytes in practice).  A wrong row length raises `ValueError`
  and leaves earlier tickets untouched.
* `Roll.review(ticket, t)` — returns `(dark, light, count)`.  Both rows are
  byte-identical to the signed originals, `count` is the number of bytes
  where the unsigned `light - dark` value is at least `t` (1..255).
* `Roll.compact()` — with all three reels, fold every frame into one row per
  reel (dark, light, xor).  Interruptible at any point.
* `Roll.backfill()` — with all three reels, write only the missing rows and
  remove nothing.
* `Roll.names()`, `Roll.volumes()`, `Roll.close()`.

Ports implement `names()`, `read(name, offset, size)` (short at EOF,
`FileNotFoundError` when missing), `write(name, offset, data)` (creates the
file), `truncate(name, size)`, `remove(name)`.  `filmroll.Port` is the
directory-backed implementation; `filmroll.GatePort` holds the next write
until released.

## Guarantees

* A ticket signed while one reel was absent (a "full" copy on each present
  reel) cold-opens on any two of the three reels, including pairs that
  contain a reel that was never filled in.
* A `write` cut to any prefix by a hard stop leaves an unusable file, never
  a readable-but-wrong one; every already-returned ticket still resolves
  after such a stop, both after capture and after compaction.
* Reels are independent directories; all persistence goes through the ports
  of the currently present reels.
* 256 frames of 32768-byte rows fit the 25 MiB portable budget after
  compaction (24 MiB of rows plus 18 KiB of headers); heap use stays well
  under 4 MiB.

## Entry points

* `python3 -m filmroll_verify` — runs the contract checks (samples,
  cross-pair cold opens, hard-stopped and paused compaction, the 256-frame
  portable-budget scenario with tracemalloc).  Non-zero exit on failure.
* `python3 -m filmroll_demo` — starts a worker that pauses compaction on
  reel A, signs a second frame from another thread, hard-stops, then cold
  opens on B+C and prints both tickets' read-back digests and counts.
* `python3 -m unittest discover -s tests` — unit tests.

`.pointwise-runtime.json` registers `verify` and `demo` as the CLI entry
points above.
