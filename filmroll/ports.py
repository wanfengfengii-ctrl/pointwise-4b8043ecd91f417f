"""Disk ports for :mod:`filmroll`.

A port is the only way the roll touches a reel.  It exposes::

    names()                     -> list of file names
    read(name, offset, size)    -> bytes (short at end of file)
    write(name, offset, data)   -> None (creates the file when needed)
    truncate(name, size)        -> None
    remove(name)                -> None

Missing files raise ``FileNotFoundError`` on ``read``, ``truncate`` and
``remove``; ``write`` creates the file.  A change that returns normally is
durable.  A port may be stopped at any instant: a ``write`` may then leave
any prefix of its data behind, while ``truncate`` and ``remove`` are each
atomic.

:class:`Port` implements the contract over one private directory; a bare
directory path passed to :func:`filmroll.open` is wrapped in one.

:class:`GatePort` wraps a port so that the next ``write`` blocks until it is
released -- handy for pausing a compaction on one reel while another thread
signs and reviews.
"""

from __future__ import annotations

import os
import threading

__all__ = ["Port", "DirPort", "DirectoryPort", "FilePort", "DiskPort",
           "GatePort"]


class Port:
    """Reference port over one directory."""

    def __init__(self, path):
        self.path = os.fspath(path)
        os.makedirs(self.path, exist_ok=True)
        self._lock = threading.RLock()

    def _target(self, name):
        if not isinstance(name, str) or not name or "/" in name or \
                os.sep in name or "\x00" in name:
            raise ValueError("invalid file name: %r" % (name,))
        return os.path.join(self.path, name)

    def names(self):
        with self._lock:
            try:
                entries = os.listdir(self.path)
            except FileNotFoundError:
                return []
        return sorted(e for e in entries if not e.startswith("."))

    def read(self, name, offset, size):
        if not isinstance(offset, int) or not isinstance(size, int):
            raise TypeError("offset and size must be integers")
        if offset < 0 or size < 0:
            raise ValueError("offset and size must be non-negative")
        target = self._target(name)
        with self._lock:
            try:
                fd = os.open(target, os.O_RDONLY)
            except FileNotFoundError:
                raise FileNotFoundError(name) from None
            try:
                if offset:
                    try:
                        os.lseek(fd, offset, os.SEEK_SET)
                    except OSError:
                        return b""
                out = []
                left = size
                while left > 0:
                    chunk = os.read(fd, min(left, 1 << 16))
                    if not chunk:
                        break
                    out.append(chunk)
                    left -= len(chunk)
                return b"".join(out)
            finally:
                os.close(fd)

    def write(self, name, offset, data):
        if not isinstance(offset, int):
            raise TypeError("offset must be an integer")
        if offset < 0:
            raise ValueError("offset must be non-negative")
        data = bytes(data)
        target = self._target(name)
        with self._lock:
            created = not os.path.exists(target)
            fd = os.open(target, os.O_WRONLY | os.O_CREAT, 0o644)
            try:
                os.lseek(fd, offset, os.SEEK_SET)
                view = memoryview(data)
                wrote = 0
                while wrote < len(view):
                    wrote += os.write(fd, view[wrote:wrote + (1 << 16)])
                if created:
                    os.fsync(fd)
            finally:
                os.close(fd)

    def truncate(self, name, size):
        if not isinstance(size, int):
            raise TypeError("size must be an integer")
        if size < 0:
            raise ValueError("size must be non-negative")
        target = self._target(name)
        with self._lock:
            try:
                os.truncate(target, size)
            except FileNotFoundError:
                raise FileNotFoundError(name) from None

    def remove(self, name):
        target = self._target(name)
        with self._lock:
            try:
                os.remove(target)
            except FileNotFoundError:
                raise FileNotFoundError(name) from None

    def __repr__(self):
        return "Port(%r)" % (self.path,)


DirPort = Port
DirectoryPort = Port
FilePort = Port
DiskPort = Port


class GatePort:
    """A port whose next write is held until ``release`` is called.

    The hold is one-shot: exactly the first write after ``arm`` blocks, and
    every later write passes through.  A paused compaction on this reel
    therefore cannot stall a capture that signs a frame during the pause.
    """

    def __init__(self, inner):
        self.inner = inner
        self._armed = False
        self._gate = threading.Event()
        self._gate.set()
        self._entered = threading.Event()
        self._entered.clear()
        self._lock = threading.Lock()

    def arm(self):
        with self._lock:
            self._armed = True
            self._entered.clear()
            self._gate.clear()

    def release(self):
        with self._lock:
            self._armed = False
        self._gate.set()

    def wait_entered(self, timeout=None):
        """Wait until a write is blocked; return ``True`` if it happened."""
        return self._entered.wait(timeout)

    def names(self):
        return self.inner.names()

    def read(self, name, offset, size):
        return self.inner.read(name, offset, size)

    def write(self, name, offset, data):
        with self._lock:
            held = self._armed
            if held:
                self._armed = False
        if held:
            self._entered.set()
            self._gate.wait()
        return self.inner.write(name, offset, data)

    def truncate(self, name, size):
        return self.inner.truncate(name, size)

    def remove(self, name):
        return self.inner.remove(name)
