"""What igni's own SQLite connection does when the worker will not answer.

aiosqlite closes a connection by asking its worker thread to stop and
waiting for the answer. A worker that already stopped, or one whose
event loop closed under it, never answers — and the wait then holds the
event loop open for ever: a test run that stops at the same place every
time, a backend whose shutdown never comes back. igni's connection gives
up on a worker that does not answer, so a close always ends.
"""

from __future__ import annotations

import asyncio
import queue
import sqlite3
import threading
from pathlib import Path

import aiosqlite
import pytest

from igni_core.core.db.engine_registry import EngineRegistry, SqliteConnectionSetup
from igni_core.core.db.sqlite_connection import SqliteConnection


@pytest.fixture
async def registry():
    registry = EngineRegistry()
    yield registry
    await registry.dispose()


def _connection(path: Path) -> SqliteConnection:
    connection = SqliteConnection(lambda: sqlite3.connect(path), iter_chunk_size=64)
    connection._thread.daemon = True
    return connection


async def test_the_async_engine_opens_ignis_own_connection(
    registry: EngineRegistry, tmp_path: Path
):
    engine = registry.get_async_engine(tmp_path / "state.db")
    async with engine.connect() as connection:
        raw = (await connection.get_raw_connection()).dbapi_connection
        assert isinstance(raw._connection, SqliteConnection)
        assert raw._connection._thread.daemon is True


async def test_the_sync_engine_leaves_the_driver_alone(registry: EngineRegistry, tmp_path: Path):
    """The bounded close is for the async driver; the sync one has no worker to wait for."""
    with registry.get_engine(tmp_path / "state.db").connect() as connection:
        assert not isinstance(connection.connection.dbapi_connection, SqliteConnection)


def test_the_async_options_name_the_connection_the_engine_should_open():
    args = SqliteConnectionSetup.async_connect_args()
    assert args["timeout"] == SqliteConnectionSetup.BUSY_TIMEOUT_SECONDS
    assert args["async_creator_fn"] == SqliteConnection.creator


async def test_a_close_ends_even_when_the_worker_will_not_answer(tmp_path: Path):
    """The hang this closes: the worker is gone and the stop is never acknowledged."""
    connection = _connection(tmp_path / "state.db")
    await connection
    # The worker waits on the queue it was started with; this one answers
    # nothing, the way a worker whose loop closed under it answers nothing.
    connection._tx = queue.SimpleQueue()
    connection.CLOSE_TIMEOUT_SECONDS = 0.2

    await asyncio.wait_for(connection.close(), timeout=5)


async def test_a_close_that_gives_up_still_lets_the_connection_go(tmp_path: Path):
    connection = _connection(tmp_path / "state.db")
    await connection
    connection._tx = queue.SimpleQueue()
    connection.CLOSE_TIMEOUT_SECONDS = 0.2

    await connection.close()

    assert connection._connection is None


async def test_a_close_that_is_answered_ends_the_worker(tmp_path: Path):
    connection = _connection(tmp_path / "state.db")
    await connection
    await connection.execute("CREATE TABLE t (n INTEGER)")

    await asyncio.wait_for(connection.close(), timeout=5)

    assert connection._connection is None
    assert not connection._thread.is_alive()


async def test_a_closed_connection_says_so_and_does_not_wait(tmp_path: Path):
    connection = _connection(tmp_path / "state.db")
    await connection
    await connection.close()

    await asyncio.wait_for(connection.close(), timeout=5)


def test_the_driver_it_replaces_would_wait_for_ever(tmp_path: Path):
    """The hang igni's connection closes, shown on the one it replaced.

    The driver's own close waits for a worker that answers nothing, and
    a cancellation does not end it: the wait is in the closing itself.
    """
    ended: list[str] = []

    def close_it() -> None:
        async def run() -> None:
            connection = aiosqlite.connect(tmp_path / "state.db")
            await connection
            connection._tx = queue.SimpleQueue()
            await connection.close()

        try:
            asyncio.run(run())
            ended.append("ended")
        except BaseException:
            ended.append("raised")

    thread = threading.Thread(target=close_it, daemon=True)
    thread.start()
    thread.join(timeout=3)

    assert ended == [], "the driver's own close ended — the hang it has is gone"
