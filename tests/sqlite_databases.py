"""Closes the Agno SQLite databases a test opened.

Every session opens its own Agno SQLite database, as do many tests, and
nothing closed them: a backend's shutdown leaves it to the process ending.
Their aiosqlite connections outlived the test's event loop, and when they
were collected, a test or more later, each one's worker thread died
answering a loop that was gone — dozens at once, which raced pytest's
thread-exception hook into a ``KeyError``.
"""

from __future__ import annotations

import asyncio
from typing import Any

from agno.db.sqlite import AsyncSqliteDb


class SqliteDatabases:
    """The Agno SQLite databases opened during one test."""

    def __init__(self) -> None:
        self.opened: list[Any] = []

    def recording(self, monkeypatch: Any) -> None:
        """Record every Agno SQLite database opened from now on."""
        init = AsyncSqliteDb.__init__
        opened = self.opened

        def init_and_record(db: AsyncSqliteDb, *args: Any, **kwargs: Any) -> None:
            init(db, *args, **kwargs)
            opened.append(db)

        monkeypatch.setattr(AsyncSqliteDb, "__init__", init_and_record)

    def close_all(self) -> None:
        """Close every recorded database, on a loop of its own."""
        if not self.opened:
            return
        loop = asyncio.new_event_loop()
        try:
            for db in self.opened:
                loop.run_until_complete(db.close())
        finally:
            loop.close()
        self.opened.clear()


__all__ = ["SqliteDatabases"]
