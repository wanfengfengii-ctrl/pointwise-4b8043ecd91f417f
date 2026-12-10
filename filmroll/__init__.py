"""filmroll: portable, crash-tolerant storage for signed film frames.

Open a roll over any two or three reels and sign, review and compact frames::

    import filmroll

    roll = filmroll.open({"A": "/disks/A", "B": "/disks/B"})
    ticket = roll.capture(dark, light)          # both rows: 32768 bytes
    dark, light, count = roll.review(ticket, 5)
    roll.close()

A directory path is accepted in place of a port object; a port may instead
be any object providing ``names``, ``read``, ``write``, ``truncate`` and
``remove``.  See :mod:`filmroll.ports` for the port contract, the directory
port and the gate port used to pause a compaction on one reel.
"""

from .core import Roll, open, ROW_BYTES, TICKET_LIMIT
from .ports import (
    Port, DirPort, DirectoryPort, FilePort, DiskPort, GatePort,
)

__all__ = [
    "open", "Roll", "ROW_BYTES", "TICKET_LIMIT",
    "Port", "DirPort", "DirectoryPort", "FilePort", "DiskPort", "GatePort",
]
