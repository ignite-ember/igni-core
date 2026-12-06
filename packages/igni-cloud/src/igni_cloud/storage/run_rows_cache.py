"""The run rows of the chats read lately, kept between turns.

Agno reads every run of a chat at the start of each turn to build the
history the model is shown. The rows are kept here as PostgreSQL sent
them, each with its row version, so the next read fetches only the rows
whose version changed (:class:`~igni_cloud.storage.cached_run_rows.CachedRunRows`).
Bounded: the most recently read chats, up to :attr:`RunRowsCache.MAX_SESSIONS`
of them and :attr:`RunRowsCache.MAX_BYTES` of run text in memory in all.
"""

from __future__ import annotations

import sys
import threading
from collections import OrderedDict
from typing import ClassVar

from igni_cloud.storage.kept_run_row import KeptRunRow
from igni_cloud.storage.run_rows_key import RunRowsKey


class RunRowsCache:
    """Each recently read chat's run rows, least recently read dropped first."""

    MAX_SESSIONS: ClassVar[int] = 16
    """The chats kept at most."""

    MAX_BYTES: ClassVar[int] = 64 * 1024 * 1024
    """The memory the kept run text takes at most, over every chat."""

    def __init__(self, max_sessions: int = MAX_SESSIONS, max_bytes: int = MAX_BYTES) -> None:
        self._max_sessions = max_sessions
        self._max_bytes = max_bytes
        self._kept: OrderedDict[RunRowsKey, tuple[KeptRunRow, ...]] = OrderedDict()
        self._bytes = 0
        self._lock = threading.Lock()

    @property
    def sessions(self) -> int:
        """The chats kept now."""
        with self._lock:
            return len(self._kept)

    @property
    def bytes(self) -> int:
        """The memory the run text kept now takes."""
        with self._lock:
            return self._bytes

    def get(self, key: RunRowsKey) -> list[KeptRunRow] | None:
        """The rows kept for ``key`` at its last read, or ``None``."""
        with self._lock:
            rows = self._kept.get(key)
            if rows is None:
                return None
            self._kept.move_to_end(key)
            return list(rows)

    def keep(self, key: RunRowsKey, rows: list[KeptRunRow]) -> None:
        """``rows`` as ``key``'s, in place of what was kept; a chat over the bound is not kept."""
        size = self.size(rows)
        with self._lock:
            self._drop(key)
            if size > self._max_bytes:
                return
            self._kept[key] = tuple(rows)
            self._bytes += size
            while len(self._kept) > self._max_sessions or self._bytes > self._max_bytes:
                self._drop(next(iter(self._kept)))

    def forget(self, key: RunRowsKey) -> None:
        """Nothing kept for ``key``."""
        with self._lock:
            self._drop(key)

    @staticmethod
    def size(rows: list[KeptRunRow] | tuple[KeptRunRow, ...]) -> int:
        """The memory the text of ``rows`` takes."""
        return sum(sys.getsizeof(row.text) for row in rows)

    def _drop(self, key: RunRowsKey) -> None:
        rows = self._kept.pop(key, None)
        if rows is not None:
            self._bytes -= self.size(rows)


__all__ = ["RunRowsCache"]
