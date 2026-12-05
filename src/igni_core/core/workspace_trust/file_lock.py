"""One writer at a time for the trust file, across every igni process.

Each desktop backend, each terminal ``igni`` and ``igni trust`` reads the
file, changes one entry and writes it back. Without a lock two of them
writing at once each write the file they read, and the later one drops the
entry the earlier one added: a folder the person trusted asks again.
"""

from __future__ import annotations

import os
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl


class TrustFileLock:
    """An exclusive lock on ``<file>.lock``, held across processes and threads."""

    def __init__(self) -> None:
        self._thread_lock = threading.Lock()

    @contextmanager
    def hold(self, path: Path) -> Iterator[None]:
        """Hold the lock that guards ``path`` for the length of the block."""
        path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = path.with_name(f".{path.name}.lock")
        with self._thread_lock:
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                self._acquire(fd)
                try:
                    yield
                finally:
                    self._release(fd)
            finally:
                os.close(fd)

    @staticmethod
    def _acquire(fd: int) -> None:
        if sys.platform == "win32":
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_EX)

    @staticmethod
    def _release(fd: int) -> None:
        if sys.platform == "win32":
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)


__all__ = ["TrustFileLock"]
