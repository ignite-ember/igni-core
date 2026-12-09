"""A session the pool lets go closes its Agno database, after its last write.

Before, nothing closed it: a long-running server kept one SQLite connection
and its aiosqlite worker thread per session it had evicted.
"""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

from agno.db.base import SessionType
from agno.db.sqlite import AsyncSqliteDb
from agno.run.background import _background_tasks as agno_detached_saves
from agno.session import AgentSession

from igni_core.backend.schemas_rpc import SessionPoolConfig
from igni_core.backend.server import BackendServer
from igni_core.backend.session_database import SessionDatabase
from igni_core.backend.session_pool import SessionPool, SessionRuntime
from tests.backend_server_factory import make_backend

SESSIONS = 5


def _workers() -> int:
    """aiosqlite worker threads alive now."""
    return sum(1 for t in threading.enumerate() if "_connection_worker_thread" in t.name)


async def _workers_settle(expected: int) -> int:
    """aiosqlite worker threads alive once those closing have ended."""
    for _ in range(100):
        if _workers() <= expected:
            break
        await asyncio.sleep(0.02)
    return _workers()


def _db(tmp_path: Path, name: str) -> AsyncSqliteDb:
    return AsyncSqliteDb(db_file=str(tmp_path / f"{name}.db"), session_table="ember_sessions")


async def _backend(tmp_path: Path, name: str) -> BackendServer:
    """A backend over a stand-in session whose database holds an open connection."""
    session = MagicMock()
    session.session_id = name
    session.db = _db(tmp_path, name)
    await session.db.get_session(name, SessionType.AGENT)
    return make_backend(session)


def _runtime(backend: BackendServer) -> SessionRuntime:
    return SessionRuntime(backend=backend, rpc_table={}, queue=[], transport=MagicMock())


class Clock:
    """A clock the test moves."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


async def _pool(tmp_path: Path, clock: Clock) -> SessionPool:
    async def factory(session_id: str) -> SessionRuntime:
        return _runtime(await _backend(tmp_path, session_id))

    default = _runtime(await _backend(tmp_path, "default"))
    return SessionPool(
        default, factory, config=SessionPoolConfig(idle_timeout_seconds=60), clock=clock
    )


async def _evict(pool: SessionPool, clock: Clock) -> list[str]:
    clock.now += 120
    return (await pool.evict_idle()).evicted_ids


async def test_evicted_sessions_leave_no_connection_open(tmp_path):
    clock = Clock()
    pool = await _pool(tmp_path, clock)
    before = _workers()
    for i in range(SESSIONS):
        await pool.get_or_create(f"s{i}")
    assert _workers() == before + SESSIONS

    assert len(await _evict(pool, clock)) == SESSIONS

    assert await _workers_settle(before) == before, "an evicted session's database is still open"
    await pool.shutdown()


async def test_shutdown_closes_every_session_s_database(tmp_path):
    clock = Clock()
    before = _workers()
    pool = await _pool(tmp_path, clock)
    for i in range(SESSIONS):
        await pool.get_or_create(f"s{i}")
    assert _workers() == before + SESSIONS + 1

    reports = await pool.shutdown()

    assert all(r.ok for r in reports)
    assert await _workers_settle(before) == before, "igni shut down with a database still open"


async def test_a_save_in_flight_is_kept_then_the_database_closes(tmp_path):
    clock = Clock()
    pool = await _pool(tmp_path, clock)
    before = _workers()
    runtime = await pool.get_or_create("s1")
    db = runtime.backend._session.db
    release = asyncio.Event()

    async def save() -> None:
        await release.wait()
        await db.upsert_session(AgentSession(session_id="s1", agent_id="a", created_at=1))

    # Agno saves a cancelled run on a detached task of its own.
    task = asyncio.ensure_future(save())
    agno_detached_saves.add(task)
    task.add_done_callback(agno_detached_saves.discard)
    eviction = asyncio.ensure_future(_evict(pool, clock))
    await asyncio.sleep(0.1)
    assert not eviction.done(), "the database closed under a save still going"

    release.set()
    assert await eviction == ["s1"]

    assert task.done() and task.exception() is None
    assert await _workers_settle(before) == before
    stored = _db(tmp_path, "s1")
    try:
        assert await stored.get_session("s1", SessionType.AGENT) is not None, "the save was lost"
    finally:
        await stored.close()
        await pool.shutdown()


async def test_a_save_that_never_ends_leaves_the_database_open(tmp_path, monkeypatch):
    monkeypatch.setattr(SessionDatabase, "SETTLE_SECONDS", 0.1)
    clock = Clock()
    pool = await _pool(tmp_path, clock)
    runtime = await pool.get_or_create("s1")
    db = runtime.backend._session.db
    stuck = asyncio.ensure_future(asyncio.Event().wait())
    agno_detached_saves.add(stuck)
    try:
        assert await _evict(pool, clock) == ["s1"]
        assert runtime.backend._database.closed is False
    finally:
        agno_detached_saves.discard(stuck)
        stuck.cancel()
    await db.close()
    await pool.shutdown()


async def test_a_session_with_a_run_going_keeps_its_database_open(tmp_path, monkeypatch):
    backend = await _backend(tmp_path, "s1")
    monkeypatch.setattr(type(backend), "processing", property(lambda _self: True))
    assert await backend.close_database() is False
    assert backend._database.closed is False
    monkeypatch.undo()
    assert await backend.close_database() is True


async def test_a_failed_close_does_not_fail_the_eviction(tmp_path, monkeypatch, caplog):
    clock = Clock()
    pool = await _pool(tmp_path, clock)
    runtime = await pool.get_or_create("s1")
    db = runtime.backend._session.db

    async def broken() -> None:
        raise OSError("disk gone")

    monkeypatch.setattr(db, "close", broken)
    clock.now += 120
    report = await pool.evict_idle()

    assert report.evicted_ids == ["s1"]
    assert report.evicted[0].shutdown.ok
    assert "closing session s1's database failed" in caplog.text
    monkeypatch.undo()
    await db.close()
    await pool.shutdown()


async def test_the_database_is_closed_once(tmp_path):
    backend = await _backend(tmp_path, "s1")
    calls: list[Any] = []
    close = backend._session.db.close

    async def counted() -> None:
        calls.append(1)
        await close()

    backend._session.db.close = counted
    runtime = _runtime(backend)
    await runtime.shutdown_safely()
    await runtime.shutdown_safely()
    assert await backend.close_database() is True
    assert calls == [1]


async def test_a_failed_teardown_still_closes_the_database(tmp_path, monkeypatch):
    backend = await _backend(tmp_path, "s1")

    async def broken() -> None:
        raise RuntimeError("teardown broke")

    monkeypatch.setattr(backend, "shutdown", broken)
    report = await _runtime(backend).shutdown_safely()
    assert report.ok is False
    assert backend._database.closed is True
