"""The session list counts each chat's runs without reading them.

The app asks for the session list after every run, and each row carries
how many runs the chat holds (``run_count``, part of the SDK's contract).
Agno only gave that by reading every run of every chat in the project.
The list now counts the stored rows instead: the same number, no run read.

On SQLite always, and on PostgreSQL when ``IGNI_TEST_DATABASE_URL`` names
a server (``tests/storage_backends.py``), where the count is the scope's.
"""

from __future__ import annotations

import time
import uuid
from pathlib import Path
from typing import Any

import pytest
from agno.db.base import SessionType
from agno.models.message import Message
from agno.run.agent import RunInput, RunOutput
from agno.session.agent import AgentSession

from igni_core.core.config.settings import Settings
from igni_core.core.db.database import Database
from igni_core.core.db.providers import SharedStorages
from igni_core.core.db.scope import Tenant, tenancy
from igni_core.core.db.urls import DatabaseUrl, Dialect
from igni_core.core.memory.manager import StorageManager
from igni_core.core.session.persistence import SessionListing
from igni_core.core.session.persistence.run_history import RunHistory

#: Each chat and the runs it holds: none, one, many, and turns with a member's run.
CHATS = {"empty": 0, "one": 1, "many": 12}


class RunsRead:
    """The session database, counting the runs each listing brings back."""

    def __init__(self, db: Any) -> None:
        self._db = db
        self.runs = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._db, name)

    async def get_sessions(self, **kwargs: Any) -> Any:
        found = await self._db.get_sessions(**kwargs)
        rows = found[0] if isinstance(found, tuple) else found
        self.runs += sum(len(getattr(s, "runs", None) or []) for s in rows)
        return found


def _run(session_id: str, n: int, parent: str | None = None) -> RunOutput:
    return RunOutput(
        run_id=f"{session_id}-{uuid.uuid4().hex[:8]}-{n}",
        agent_id="igni",
        session_id=session_id,
        parent_run_id=parent,
        input=RunInput(input_content=f"question {n}"),
        messages=[
            Message(role="system", content="You are igni. " * 200),
            Message(role="user", content=f"question {n}"),
            Message(role="assistant", content=f"answer {n}"),
        ],
    )


async def _store(db: Any, session_id: str, runs: list[RunOutput]) -> None:
    now = int(time.time())
    await RunHistory(db).save(
        AgentSession(
            session_id=session_id,
            agent_id="igni",
            runs=runs,
            session_data={"session_name": session_id},
            created_at=now,
            updated_at=now,
        )
    )


@pytest.fixture
def tenant() -> Tenant:
    return Tenant(org="org-acme", producer=f"person:{uuid.uuid4().hex[:8]}")


@pytest.fixture
def settings(tmp_path: Path, database_url: DatabaseUrl, tenant: Tenant) -> Settings:
    """A shared database prepared as ``igni migrate`` prepares it, the process signed in."""
    settings = Settings()
    settings.storage.data_dir = str(tmp_path / "data")
    settings.storage.database_url = database_url.url
    Database(database_url)
    SharedStorages.for_url(database_url).prepare(database_url)
    tenancy.use(lambda: tenant)
    return settings


@pytest.fixture
async def db(settings: Settings) -> Any:
    """The project's chats: one with no runs, one with one, one with many and a member's."""
    db = StorageManager.build_db(settings)
    for session_id, turns in CHATS.items():
        runs = [_run(session_id, n) for n in range(turns)]
        if turns > 1:
            runs.append(_run(session_id, turns, parent=runs[0].run_id))
        await _store(db, session_id, runs)
    return db


async def _counts_by_reading(db: Any) -> dict[str, int]:
    """What the list said before: every run read, and counted."""
    sessions = await db.get_sessions(session_type=SessionType.AGENT, deserialize=True)
    rows = sessions[0] if isinstance(sessions, tuple) else sessions
    return {s.session_id: len(s.runs or []) for s in rows}


async def test_the_list_reads_no_run_and_counts_each_chat_s_runs(db: Any) -> None:
    counted = RunsRead(db)

    listed = await SessionListing(counted).list_sessions()

    assert listed.ok, listed.error
    assert counted.runs == 0
    by_id = {row.session_id: row.run_count for row in listed.value}
    assert by_id == {"empty": 0, "one": 1, "many": 13}
    assert by_id == await _counts_by_reading(db), "the number the runs gave"


async def test_a_new_run_is_counted_and_a_deleted_one_is_not(db: Any) -> None:
    stored = await db.get_session(session_id="one", session_type=SessionType.AGENT)
    await _store(db, "one", [*stored.runs, _run("one", 1), _run("one", 2)])
    await _store(db, "many", [])

    listed = await SessionListing(db).list_sessions()

    by_id = {row.session_id: row.run_count for row in listed.value}
    assert by_id == {"empty": 0, "one": 3, "many": 0}
    assert by_id == await _counts_by_reading(db)


async def test_a_shared_database_counts_only_the_scope_s_own_runs(
    db: Any, settings: Settings, database_url: DatabaseUrl, tenant: Tenant
) -> None:
    """Another producer's chat of the same id holds runs of its own; they are not ours."""
    if database_url.dialect is not Dialect.POSTGRESQL:
        pytest.skip("a SQLite file is one scope")
    tenancy.use(lambda: Tenant(org="org-acme", producer=f"person:{uuid.uuid4().hex[:8]}"))
    theirs = StorageManager.build_db(settings)
    await _store(theirs, "one", [_run("one", n) for n in range(5)])
    tenancy.use(lambda: tenant)

    listed = await SessionListing(db).list_sessions()

    by_id = {row.session_id: row.run_count for row in listed.value}
    assert by_id == {"empty": 0, "one": 1, "many": 13}
