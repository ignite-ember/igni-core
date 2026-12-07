"""Closes the Agno databases a test opened, and fails a test that leaks a connection.

Every session opens its own Agno SQLite database, as do many tests, and
nothing closed them: a backend's shutdown leaves it to the process ending.
Their aiosqlite connections outlived the test's event loop, and when they
were collected, a test or more later, each one's worker thread died
answering a loop that was gone — dozens at once, which raced pytest's
thread-exception hook into a ``KeyError``.

:class:`SqliteDatabases` records each one opened during a test and closes
them all when the test is done. :class:`LeakedConnections`
catches aiosqlite's "deleted before being closed" warning while a test runs
and fails the test instead.
"""

from __future__ import annotations

import asyncio
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from agno.db.sqlite import AsyncSqliteDb

#: What aiosqlite warns when a connection is collected while still open.
LEAK_WARNING = "was deleted before being closed"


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


class LeakedConnections:
    """Fails the test during which an aiosqlite connection was collected open."""

    @staticmethod
    @contextmanager
    def failing() -> Iterator[None]:
        """Watch the warnings inside; fail on a leak, pass every other warning on."""
        with warnings.catch_warnings(record=True) as caught:
            yield
        leaks = [str(w.message) for w in caught if LeakedConnections._is_leak(w)]
        for w in caught:
            if not LeakedConnections._is_leak(w):
                warnings.warn_explicit(w.message, w.category, w.filename, w.lineno, source=w.source)
        if leaks:
            pytest.fail(
                "aiosqlite connections collected without being closed:\n" + "\n".join(leaks)
            )

    @staticmethod
    def _is_leak(warning: warnings.WarningMessage) -> bool:
        return issubclass(warning.category, ResourceWarning) and LEAK_WARNING in str(
            warning.message
        )


__all__ = ["LEAK_WARNING", "LeakedConnections", "SqliteDatabases"]
