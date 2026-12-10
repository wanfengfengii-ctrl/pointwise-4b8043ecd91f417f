"""The film roll: portable, crash-tolerant storage of signed film frames.

Public entry point: :func:`open`.

A roll is opened over a mapping of reel name (``"A"``, ``"B"`` or ``"C"``)
to a *port*.  Any two or all three reels may be present.  A port exposes
``names``, ``read``, ``write``, ``truncate`` and ``remove`` (see
:mod:`filmroll.ports`); a bare directory path is accepted as sugar.

Frame storage
-------------
Every signed frame gets a random 64-bit *nonce*.  A ticket is ``b"FR"``
followed by the nonce -- ten bytes, well under the 64-byte limit.  All files
of a frame are named after its nonce, so a ticket needs no other metadata to
find its rows::

    frb-<16 hex nonce>-<generation>

    offset  0   8  b"FRBLKv1\\n"       magic
    offset  8   8  nonce   (u64 LE)    matches the file name
    offset 16   4  generation (u32 LE) matches the file name
    offset 20   1  kind: 0 full, 1 dark, 2 light, 3 xor
    offset 21   2  row length (u16 LE, 32768)
    offset 23  ..  rows

A *full* block holds both rows; a single-row block holds dark, light or
``dark ^ light``.  Both rows are reconstructed from any two of the three
single rows, and a full block holds both by itself.

A block is usable only when its length is exactly the advertised length and
its header agrees with its name.  A ``write`` that persisted only an
arbitrary prefix (a hard stop) therefore leaves an unusable file, never a
readable but wrong one.  A block file is never overwritten by a different
frame: every signing or compaction of a frame uses a fresh generation in its
name, and the counter starts above the largest generation observed on the
reels, torn files included.

Signing
-------
With two reels present :meth:`Roll.capture` writes a complete *full* copy of
the frame to each of them.  Every pair of the three reels intersects every
other pair, so a ticket signed while one reel was absent reads back on any
two reels later -- even on a reel that was never back-filled and even if the
absent reel never appears again.

With all three reels present capture writes the canonical split (dark to A,
light to B, xor to C), keeping a frame at three rows and still readable on
every pair.

Review
------
:meth:`Roll.review` lists the frame's files by name on every present reel,
prefers any complete full block, and otherwise recombines two single rows.
It never trusts a stale inventory, so a concurrent or interrupted
:meth:`Roll.compact` cannot hide rows that are still on the reels.

Compaction
----------
:meth:`Roll.compact` (all three reels) rewrites every frame into the
canonical split under a fresh generation and only then removes that frame's
superseded blocks.  At every instant some subset of a frame's reels
reconstructs both rows, so a hard stop at any moment still lets a cold open
of any two reels honour every ticket that had already been returned.  Once
compaction returns, each frame holds exactly three rows of 32 KiB: 256
frames occupy 24 MiB plus 18 KiB of headers, below the 25 MiB budget.

:meth:`Roll.backfill` is the gentler alternative: it writes only the missing
canonical rows and removes nothing.

Concurrency
-----------
Port I/O runs outside the roll lock.  A capture that runs while a compaction
is paused on one reel therefore completes, and reviews of old and new
tickets both read what the reels hold at that instant.
"""

from __future__ import annotations

import os
import secrets
import threading
import time

from . import layout
from .layout import (
    HDR_LEN, KIND_DARK, KIND_FULL, KIND_LIGHT, KIND_XOR, ROW_BYTES,
    TICKET_LIMIT, VOLUMES, VOLUME_KIND,
)
from .ports import Port

__all__ = ["open", "Roll", "ROW_BYTES", "TICKET_LIMIT"]

_RETRIES = 8


# ----------------------------------------------------------------------
# port helpers
# ----------------------------------------------------------------------
def as_port(value):
    """Return ``value`` as a port, accepting a directory path as sugar."""
    if isinstance(value, (str, bytes, os.PathLike)):
        return Port(value)
    for method in ("names", "read", "write", "truncate", "remove"):
        if not callable(getattr(value, method, None)):
            raise TypeError("port is missing the %r method" % (method,))
    return value


def _names(port):
    try:
        return list(port.names())
    except FileNotFoundError:
        return []


def _read_exact(port, name, offset, size):
    """Read ``size`` bytes; ``None`` when the file ends first or is gone."""
    if size <= 0:
        return b""
    pieces = []
    got = 0
    while got < size:
        try:
            piece = port.read(name, offset + got, size - got)
        except FileNotFoundError:
            return None
        if not piece:
            return None
        pieces.append(piece)
        got += len(piece)
    return b"".join(pieces)


def _remove(port, name):
    try:
        port.remove(name)
    except FileNotFoundError:
        pass


def _xor(a, b):
    return bytes(x ^ y for x, y in zip(a, b))


def _canonical_vol(kind):
    for vol, k in VOLUME_KIND.items():
        if k == kind:
            return vol
    return None


def _prefix(nonce):
    return "%s%016x-" % (layout.BLOCK_TAG, nonce)


class _Block:
    """One validated block file of one frame generation on one reel."""

    __slots__ = ("nonce", "gen", "kind", "rowlen", "port", "name", "vol")

    def __init__(self, nonce, gen, kind, rowlen, port, name, vol):
        self.nonce = nonce
        self.gen = gen
        self.kind = kind
        self.rowlen = rowlen
        self.port = port
        self.name = name
        self.vol = vol

    def order_key(self):
        return (self.gen, self.vol == _canonical_vol(self.kind))


def _inspect(port, name, nonce, gen, vol):
    """Validate one block file; return a :class:`_Block` or ``None``."""
    raw = _read_exact(port, name, 0, HDR_LEN)
    head = layout.parse_header(raw, nonce)
    if head is None:
        return None
    head_gen, kind, rowlen = head
    if head_gen != gen:
        return None
    size = HDR_LEN + layout.KIND_ROWS[kind] * rowlen
    # A one-byte probe at ``size - 1``: a short file yields nothing, an exact
    # file yields one byte, a longer file yields two.
    try:
        tail = port.read(name, size - 1, 2)
    except FileNotFoundError:
        return None
    if len(tail) != 1:
        return None
    return _Block(nonce, gen, kind, rowlen, port, name, vol)


def _read_full(block):
    raw = _read_exact(block.port, block.name, HDR_LEN, 2 * block.rowlen)
    if raw is None:
        return None
    return raw[:block.rowlen], raw[block.rowlen:]


def _read_single(block):
    return _read_exact(block.port, block.name, HDR_LEN, block.rowlen)


def _decode(blocks):
    """Reconstruct ``(dark, light)`` from block candidates, or ``None``."""
    full = sorted((b for b in blocks if b.kind == KIND_FULL),
                  key=_Block.order_key, reverse=True)
    for blk in full:
        rows = _read_full(blk)
        if rows is not None:
            return rows
    singles = {}
    for kind in (KIND_DARK, KIND_LIGHT, KIND_XOR):
        wedge = sorted((b for b in blocks if b.kind == kind),
                       key=_Block.order_key, reverse=True)
        for blk in wedge:
            raw = _read_single(blk)
            if raw is not None:
                singles[kind] = raw
                break
    dark = singles.get(KIND_DARK)
    light = singles.get(KIND_LIGHT)
    xor = singles.get(KIND_XOR)
    if dark is not None and light is not None:
        return dark, light
    if xor is not None:
        if dark is not None:
            return dark, _xor(xor, dark)
        if light is not None:
            return _xor(xor, light), light
    return None


class Roll:
    """One roll group opened over two or three of the reels A, B, C."""

    def __init__(self, ports):
        if not isinstance(ports, dict):
            raise TypeError("ports must be a mapping keyed by reel name")
        unknown = set(ports) - set(VOLUMES)
        if unknown:
            raise ValueError("unknown reel(s): %s" % ", ".join(
                sorted(map(str, unknown))))
        if len(ports) < 2:
            raise ValueError("a roll needs at least two reels")
        self._ports = {vol: as_port(ports[vol])
                       for vol in VOLUMES if vol in ports}
        self._lock = threading.RLock()
        self._closed = False
        self._active = set()          # (reel, name) being written right now
        self._gen = 0
        self._scan_generation()

    # ------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------
    def _check_open(self):
        if self._closed:
            raise RuntimeError("roll is closed")

    def volumes(self):
        """The reel names this roll was opened on, in A, B, C order."""
        return tuple(self._ports)

    def names(self):
        """File names on each present reel, keyed by reel name."""
        with self._lock:
            ports = dict(self._ports)
        return {vol: _names(port) for vol, port in ports.items()}

    def close(self):
        """Close the roll; reels may be swapped afterwards."""
        with self._lock:
            self._closed = True
            self._ports = {}
            self._active = set()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def _snapshot(self):
        with self._lock:
            if self._closed:
                raise RuntimeError("roll is closed")
            return dict(self._ports)

    def _scan_generation(self):
        """Start the generation counter above every block name on the reels."""
        highest = 0
        for port in self._ports.values():
            for name in _names(port):
                parsed = layout.parse_block(name)
                if parsed is not None and parsed[1] > highest:
                    highest = parsed[1]
        self._gen = highest

    # ------------------------------------------------------------------
    # lookup
    # ------------------------------------------------------------------
    def _blocks(self, nonce, ports):
        """Current, valid block candidates for a frame, read from the reels."""
        found = []
        gen_prefix = _prefix(nonce)
        for vol, port in ports.items():
            for name in _names(port):
                if not name.startswith(gen_prefix):
                    continue
                parsed = layout.parse_block(name)
                if parsed is None or parsed[0] != nonce:
                    continue
                blk = _inspect(port, name, nonce, parsed[1], vol)
                if blk is not None:
                    found.append(blk)
        return found

    def _recover(self, nonce):
        """Return ``(dark, light)`` from current reel contents, or ``None``."""
        for attempt in range(_RETRIES):
            ports = self._snapshot()
            blocks = self._blocks(nonce, ports)
            if not blocks:
                # Nothing usable is on the present reels.  Compaction
                # publishes before it removes, so a look that finds nothing
                # is conclusive: no retry can conjure a block.
                return None
            rows = _decode(blocks)
            if rows is not None:
                return rows
            if attempt + 1 < _RETRIES:
                # A concurrent compaction may sit between publishing the new
                # generation and unlinking the old one.  It never removes the
                # last readable copy, so re-listing resolves the race.
                time.sleep(0.002 * (attempt + 1))
        return None

    # ------------------------------------------------------------------
    # signing
    # ------------------------------------------------------------------
    def capture(self, dark, light):
        """Sign one frame and return a ticket of at most 64 bytes."""
        self._check_open()
        if not isinstance(dark, (bytes, bytearray, memoryview)) or \
                not isinstance(light, (bytes, bytearray, memoryview)):
            raise ValueError("rows must be bytes")
        dark = bytes(dark)
        light = bytes(light)
        if len(dark) != ROW_BYTES or len(light) != ROW_BYTES:
            raise ValueError("each row must be exactly %d bytes" % ROW_BYTES)
        nonce = secrets.randbits(64)
        with self._lock:
            if self._closed:
                raise RuntimeError("roll is closed")
            ports = dict(self._ports)
            if len(ports) == 3:
                plan = {vol: VOLUME_KIND[vol] for vol in ports}
            else:
                plan = {vol: KIND_FULL for vol in ports}
            gen = self._gen + 1
            self._gen = gen
            names = {}
            payloads = {}
            for vol, kind in plan.items():
                name = layout.block_name(nonce, gen)
                names[vol] = name
                if kind == KIND_FULL:
                    rows = (dark, light)
                elif kind == KIND_DARK:
                    rows = (dark,)
                elif kind == KIND_LIGHT:
                    rows = (light,)
                else:
                    rows = (_xor(dark, light),)
                payloads[vol] = (layout.make_header(nonce, gen, kind) +
                                 b"".join(rows))
                self._active.add((vol, name))
            ordered = list(plan)
        written = []
        try:
            for vol in ordered:
                ports[vol].write(names[vol], 0, payloads[vol])
                written.append(vol)
        except BaseException:
            with self._lock:
                for vol in ordered:
                    self._active.discard((vol, names[vol]))
            for vol in written:
                _remove(ports[vol], names[vol])
            raise
        with self._lock:
            for vol in ordered:
                self._active.discard((vol, names[vol]))
        return layout.make_ticket(nonce)

    # ------------------------------------------------------------------
    # review
    # ------------------------------------------------------------------
    def review(self, ticket, t):
        """Return ``(dark, light, count)`` for a signed ticket.

        ``count`` counts bytes whose unsigned light-minus-dark value is at
        least ``t``; ``t`` is an integer in 1..255.
        """
        self._check_open()
        if not isinstance(t, int) or isinstance(t, bool):
            raise ValueError("threshold must be an integer in 1..255")
        if not 1 <= t <= 255:
            raise ValueError("threshold must be an integer in 1..255")
        nonce = layout.parse_ticket(ticket)
        rows = self._recover(nonce)
        if rows is None:
            raise LookupError("ticket is not available on the present reels")
        dark, light = rows
        count = 0
        for d, l in zip(dark, light):
            if l - d >= t:
                count += 1
        return dark, light, count

    # ------------------------------------------------------------------
    # compaction and back-fill
    # ------------------------------------------------------------------
    def compact(self):
        """Fold every frame into the canonical one-row-per-reel layout.

        Requires all three reels.  Returns normally only once the new layout
        is durable and the superseded blocks of every processed frame are
        gone.  Safe to interrupt at any point: a cold open of any two reels
        still honours all returned tickets.
        """
        self._check_open()
        with self._lock:
            if self._closed:
                raise RuntimeError("roll is closed")
            if set(self._ports) != set(VOLUMES):
                raise ValueError("compaction needs all three reels")
            snapshot = {vol: list(_names(por))
                        for vol, por in self._ports.items()}
            gen = self._gen + 1
            self._gen = gen
        nonces = set()
        for names in snapshot.values():
            for name in names:
                parsed = layout.parse_block(name)
                if parsed is not None:
                    nonces.add(parsed[0])
        for nonce in sorted(nonces):
            rows = self._recover(nonce)
            if rows is None:
                continue
            with self._lock:
                ports = dict(self._ports)
                if self._closed:
                    raise RuntimeError("roll is closed")
            dark, light = rows
            names = {}
            payloads = {}
            for vol, kind in VOLUME_KIND.items():
                name = layout.block_name(nonce, gen)
                names[vol] = name
                if kind == KIND_DARK:
                    body = dark
                elif kind == KIND_LIGHT:
                    body = light
                else:
                    body = _xor(dark, light)
                payloads[vol] = layout.make_header(nonce, gen, kind) + body
            with self._lock:
                for vol in ports:
                    self._active.add((vol, names[vol]))
            written = []
            try:
                for vol in ports:
                    ports[vol].write(names[vol], 0, payloads[vol])
                    written.append(vol)
            except BaseException:
                with self._lock:
                    for vol in ports:
                        self._active.discard((vol, names[vol]))
                for vol in written:
                    _remove(ports[vol], names[vol])
                raise
            with self._lock:
                for vol in ports:
                    self._active.discard((vol, names[vol]))
            # Both rows are durable on all three reels, so this frame's old
            # blocks may go.  Every other frame keeps every copy it had.
            for port, name in self._old_blocks(nonce, gen):
                _remove(port, name)
            del dark, light, payloads
        self._gc(gen - 1)
        with self._lock:
            self._gen = max(self._gen, gen)

    def backfill(self):
        """Write the missing canonical rows of frames onto the present reels.

        A frame signed while one reel was absent holds a full copy on each
        present reel.  With all three reels present again, this fills in the
        missing dark / light / xor blocks.  Nothing is removed, so a hard
        stop is harmless.  Returns the number of frames touched; needs all
        three reels.
        """
        self._check_open()
        with self._lock:
            if self._closed:
                raise RuntimeError("roll is closed")
            if set(self._ports) != set(VOLUMES):
                raise ValueError("back-fill needs all three reels")
            ports = dict(self._ports)
        nonces = set()
        for port in ports.values():
            for name in _names(port):
                parsed = layout.parse_block(name)
                if parsed is not None:
                    nonces.add(parsed[0])
        filled = 0
        for nonce in sorted(nonces):
            rows = self._recover(nonce)
            if rows is None:
                continue
            kinds = {blk.kind for blk in self._blocks(nonce, ports)}
            if all(kind in kinds for kind in VOLUME_KIND.values()):
                continue
            dark, light = rows
            with self._lock:
                gen = self._gen + 1
                self._gen = gen
                names = {vol: layout.block_name(nonce, gen)
                         for vol in VOLUME_KIND}
                for vol in VOLUME_KIND:
                    self._active.add((vol, names[vol]))
            try:
                for vol, kind in VOLUME_KIND.items():
                    if kind == KIND_DARK:
                        body = dark
                    elif kind == KIND_LIGHT:
                        body = light
                    else:
                        body = _xor(dark, light)
                    ports[vol].write(names[vol], 0,
                                     layout.make_header(nonce, gen, kind) +
                                     body)
            except BaseException:
                with self._lock:
                    for vol in VOLUME_KIND:
                        self._active.discard((vol, names[vol]))
                raise
            with self._lock:
                for vol in VOLUME_KIND:
                    self._active.discard((vol, names[vol]))
            filled += 1
            del dark, light
        return filled

    def _old_blocks(self, nonce, keep_gen):
        """Block files of ``nonce`` older than ``keep_gen`` (not mid-write)."""
        stale = []
        gen_prefix = _prefix(nonce)
        with self._lock:
            ports = dict(self._ports)
            active = set(self._active)
        for vol, port in ports.items():
            for name in _names(port):
                if not name.startswith(gen_prefix):
                    continue
                if (vol, name) in active:
                    continue
                parsed = layout.parse_block(name)
                if parsed is None or parsed[0] != nonce:
                    continue
                if parsed[1] < keep_gen:
                    stale.append((port, name))
        return stale

    def _gc(self, max_gen):
        """Delete invalid block files whose generation is at most ``max_gen``."""
        with self._lock:
            ports = dict(self._ports)
            active = set(self._active)
        for vol, port in ports.items():
            for name in _names(port):
                if (vol, name) in active:
                    continue
                parsed = layout.parse_block(name)
                if parsed is None or parsed[1] > max_gen:
                    continue
                blk = _inspect(port, name, parsed[0], parsed[1], vol)
                if blk is None:
                    _remove(port, name)


def open(ports):
    """Open a roll over a mapping of reel name to port (or directory path)."""
    return Roll(ports)
