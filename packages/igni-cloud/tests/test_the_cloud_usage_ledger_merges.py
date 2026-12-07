"""A cloud session's usage ledger merges with what the row already holds.

The cloud stores a session's row under its scope: the id carries the scope
and the row's ``user_id`` is the scope's. The merge that keeps a run's
tokens — the one that reads the stored row before writing — must read it
with the id as it is. Read through the scoped reader, the scope lands
twice, the row is not found, and a write carrying an older ledger drops
the runs a newer one had counted.

Only PostgreSQL: the cloud's storage is the scoped one, and the rows are
under row-level security, so the test connects as the producer's own role
— as the guest does.
"""

from __future__ import annotations

import time
from collections.abc import Iterator

import pytest
from agno.db.base import SessionType
from agno.session import AgentSession
from igni_cloud.db.rls import ProducerRoles
from igni_cloud.producer import ProducerIncarnation, ProducerRef
from igni_cloud.storage.agno_table_cache import AgnoTableCache
from igni_cloud.storage.postgres import PostgresStorage
from igni_cloud.storage.scoped_agno import ScopedAsyncPostgresDb

from igni_core.core.db.database import Database
from igni_core.core.db.engine import engines
from igni_core.core.db.scope import StorageScope, Tenant
from igni_core.core.db.urls import DatabaseUrl
from igni_core.core.memory.manager import StorageManager
from igni_core.core.session.session_usage import SessionUsage

#: Agno's own tables, as the platform makes them: the producer's role may not create tables.
SESSIONS = StorageManager.SESSION_TABLE
MEMORIES = StorageManager.MEMORY_TABLE
#: The producer's incarnation, as the platform grants a role for it.
INCARNATION = ProducerIncarnation.of(ProducerRef.parse("person:ada"), "m-1")
TENANT = Tenant(org="org-usage", producer=INCARNATION.stored)


@pytest.fixture(scope="module")
def producer(postgres_url: str) -> Iterator[DatabaseUrl]:
    """A producer's own role and database, as the platform sets one up."""
    admin = DatabaseUrl.parse(postgres_url)
    Database(admin)
    PostgresStorage().prepare(admin)
    credentials = ProducerRoles(admin).grant(TENANT.org, INCARNATION)
    yield DatabaseUrl.parse(credentials.database_url)
    engines.dispose_sync()


@pytest.fixture
def storage(producer: DatabaseUrl):
    """A scoped cloud storage on the producer's own database."""
    storage = ScopedAsyncPostgresDb(
        scope=StorageScope.for_tenant(TENANT, project="p1"),
        tables=AgnoTableCache(),
        db_engine=engines.get_async_engine(producer),
        session_table=SESSIONS,
        memory_table=MEMORIES,
        create_schema=False,
    )
    yield storage
    engines.dispose_sync()


def _ledger(data) -> dict:
    ledger = (data or {}).get("session_usage") or {}
    return {run: entry.get("reported", {}) for run, entry in ledger.items()}


async def _write(storage, session_id: str, data: dict) -> None:
    """The row as the cloud stores it: the scoped storage scopes the id and the user."""
    now = int(time.time())
    session = AgentSession(
        session_id=session_id,
        user_id=storage._scoped_user_id,
        session_data=data,
        created_at=now,
        updated_at=now,
    )
    await storage.upsert_session(session, deserialize=False)


async def _stored(storage, session_id: str):
    row = await storage.get_session(
        session_id=session_id, session_type=SessionType.AGENT, deserialize=False
    )
    return row["session_data"] if isinstance(row, dict) else row.session_data


async def test_a_stale_write_keeps_the_runs_the_row_already_counted(storage):
    """A write carrying an older ledger does not drop the newer counts."""
    SessionUsage.install()

    await _write(
        storage, "s1", {"session_usage": {"r1": {"reported": {"input": 100, "output": 10}}}}
    )
    await _write(storage, "s1", {"session_usage": {"r1": {"reported": {"input": 50, "output": 5}}}})

    counts = _ledger(await _stored(storage, "s1"))
    assert counts["r1"]["input"] == 100, "the older write dropped what the row held"
    assert counts["r1"]["output"] == 10


async def test_the_row_holds_the_runs_of_both_writes(storage):
    """Two runs, written one after the other, are both counted."""
    SessionUsage.install()

    await _write(
        storage, "s2", {"session_usage": {"r1": {"reported": {"input": 100, "output": 10}}}}
    )
    await _write(storage, "s2", {"session_usage": {"r2": {"reported": {"input": 7, "output": 3}}}})

    counts = _ledger(await _stored(storage, "s2"))
    assert set(counts) == {"r1", "r2"}, counts
    assert counts["r1"]["input"] == 100
    assert counts["r2"]["input"] == 7


async def test_the_row_does_not_grow_with_every_write(storage):
    """The merged ledger is a row of its own, not a copy of the history."""
    SessionUsage.install()

    await _write(
        storage, "s3", {"session_usage": {"r1": {"reported": {"input": 100, "output": 10}}}}
    )
    size_first = len(str(await _stored(storage, "s3")))

    for index in range(2, 12):
        await _write(
            storage,
            "s3",
            {"session_usage": {f"r{index}": {"reported": {"input": 100, "output": 10}}}},
        )
    size_last = len(str(await _stored(storage, "s3")))

    # Ten runs are held in the ledger, so the row grows with the runs it counts — but a
    # broken merge copies the whole history into every write, which shows as a much larger row.
    assert size_last < size_first * 12, (size_first, size_last)
