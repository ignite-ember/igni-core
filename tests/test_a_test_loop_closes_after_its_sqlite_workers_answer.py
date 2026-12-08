"""A test's event loop closes only after its aiosqlite workers have answered it."""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path

import aiosqlite

from tests.sqlite_workers import SqliteWorkers


def _slow(done: threading.Event) -> None:
    time.sleep(0.3)
    done.set()


def test_a_query_cut_by_a_cancel_is_answered_before_the_loop_closes(tmp_path: Path) -> None:
    """The cancelled task ends at once; the loop still waits for its query to finish."""
    done = threading.Event()
    loop = SqliteWorkers.settled_loop()

    async def cut() -> aiosqlite.Connection:
        db = await aiosqlite.connect(tmp_path / "state.db")
        query = asyncio.ensure_future(db._execute(_slow, done))
        await asyncio.sleep(0.01)
        query.cancel()
        return db

    db = loop.run_until_complete(cut())
    loop.close()

    assert done.is_set(), "the loop closed with the query still on its worker"
    asyncio.run(db.close())


def test_a_task_that_never_ends_is_cancelled_before_the_loop_closes() -> None:
    """What is still waiting when the loop closes is cancelled while it runs."""
    loop = SqliteWorkers.settled_loop()
    stuck = loop.create_task(asyncio.Event().wait())

    loop.close()

    assert stuck.cancelled()


def test_a_loop_whose_clock_a_test_stopped_still_waits_for_its_workers(
    tmp_path: Path, monkeypatch
) -> None:
    """A test that stops ``time.monotonic`` stops the loop's timers; closing does not need them."""
    done = threading.Event()
    loop = SqliteWorkers.settled_loop()
    db = loop.run_until_complete(aiosqlite.connect(tmp_path / "state.db"))
    monkeypatch.setattr("time.monotonic", lambda: 5.0)
    query = asyncio.ensure_future(db._execute(_slow, done), loop=loop)
    loop.call_soon(query.cancel)

    loop.close()

    assert done.is_set(), "the loop closed with the query still on its worker"
    monkeypatch.undo()
    asyncio.run(db.close())
