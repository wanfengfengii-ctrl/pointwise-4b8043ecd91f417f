"""On-disc formats for :mod:`filmroll`.

Every signed frame gets a random 64-bit *nonce*.  A ticket is simply
``b"FR"`` followed by that nonce (10 bytes), so no volume has to agree on a
serial counter and tickets survive compaction, crashes and cold opens.

A frame is stored in self-describing *block* files named::

    frb-<16 lowercase hex nonce>-<generation>

with this content::

    offset 0   8   b"FRBLKv1\\n"      magic
    offset 8   8   nonce   (u64 LE)  must match the file name
    offset 16  4   generation (u32 LE) must match the file name
    offset 20  1   kind (0 full, 1 dark, 2 light, 3 xor)
    offset 21  2   row length (u16 LE, 32768)
    offset 23  ..  rows

Kind 0 (full) holds dark then light; kinds 1..3 hold one row.  A block is
usable only when its file length equals the advertised length.  A write that
stopped after an arbitrary prefix therefore leaves an unusable file behind
instead of corrupting a readable one, and an existing file is never
overwritten: a new generation gets a new name.

The canonical compacted layout stores one kind per volume: dark, light and
``dark ^ light`` (xor).  Any two of those three rows reconstruct both rows.

Before compaction a frame is written *in full* to every volume that was
present at sign-off, so any two of the three volumes still hold a complete
copy -- even if the third volume was never back-filled.
"""

from __future__ import annotations

import struct

MAGIC = b"FRBLKv1\n"
HEADER = struct.Struct("<8sQIBH")
HDR_LEN = HEADER.size          # 23

KIND_FULL = 0
KIND_DARK = 1
KIND_LIGHT = 2
KIND_XOR = 3
KINDS = (KIND_FULL, KIND_DARK, KIND_LIGHT, KIND_XOR)
KIND_ROWS = {KIND_FULL: 2, KIND_DARK: 1, KIND_LIGHT: 1, KIND_XOR: 1}

ROW_BYTES = 32768
MAX_ROW_BYTES = 0xFFFF

TICKET_PREFIX = b"FR"
TICKET_BYTES = 2 + 8
TICKET_LIMIT = 64

VOLUMES = ("A", "B", "C")
VOLUME_KIND = {"A": KIND_DARK, "B": KIND_LIGHT, "C": KIND_XOR}

BLOCK_TAG = "frb-"
TMP_TAG = "frt-"
PENDING = "fr-pending"
MARK_MAGIC = b"FRMRKv1\n"
MARK = struct.Struct("<8sQI")
MARK_LEN = MARK.size           # 21


def block_name(nonce, gen):
    return "%s%016x-%d" % (BLOCK_TAG, nonce, gen)


def parse_block(name):
    """Return ``(nonce, gen)`` for a canonical block name, else ``None``."""
    if not isinstance(name, str) or not name.startswith(BLOCK_TAG):
        return None
    rest = name[len(BLOCK_TAG):]
    head, sep, tail = rest.partition("-")
    if not sep or len(head) != 16 or not tail.isdigit():
        return None
    if head != head.lower():
        return None
    try:
        return int(head, 16), int(tail)
    except ValueError:
        return None


def parse_tmp(name):
    """Return ``(nonce, gen)`` for a temporary block name, else ``None``."""
    if not isinstance(name, str) or not name.startswith(TMP_TAG):
        return None
    return parse_block(BLOCK_TAG + name[len(TMP_TAG):])


def make_header(nonce, gen, kind, rowlen=ROW_BYTES):
    return HEADER.pack(MAGIC, nonce, gen, kind, rowlen)


def parse_header(raw, nonce):
    """Validate a block header read from a file named for ``nonce``."""
    if raw is None or len(raw) != HDR_LEN:
        return None
    magic, stored, gen, kind, rowlen = HEADER.unpack(raw)
    if magic != MAGIC or stored != nonce:
        return None
    if kind not in KINDS or rowlen != ROW_BYTES:
        return None
    return gen, kind, rowlen


def block_size(kind, rowlen=ROW_BYTES):
    return HDR_LEN + KIND_ROWS[kind] * rowlen


def make_ticket(nonce):
    return TICKET_PREFIX + nonce.to_bytes(8, "little")


def parse_ticket(ticket):
    if not isinstance(ticket, (bytes, bytearray, memoryview)):
        raise ValueError("ticket must be bytes")
    data = bytes(ticket)
    if len(data) != TICKET_BYTES or data[:2] != TICKET_PREFIX:
        raise ValueError("malformed ticket")
    return int.from_bytes(data[2:], "little")


def make_mark(nonce, gen):
    return MARK.pack(MARK_MAGIC, nonce, gen)


def parse_mark(raw):
    if raw is None or len(raw) < MARK_LEN:
        return None
    magic, nonce, gen = MARK.unpack(raw[:MARK_LEN])
    if magic != MARK_MAGIC:
        return None
    return nonce, gen
