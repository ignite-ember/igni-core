"""A key of a session's data is read and written without the chat's runs.

Agno attaches every stored run to a session it reads, and each run
carries the whole prompt it was asked with. Reading one ``session_data``
key — the usage ledger after every model call, the session's name after
every turn — read the whole chat each time, so the bytes a turn read from
the database grew with the chat: on a cloud VM a ~100-turn chat had its
guest receive 2.8 GiB from the shared database in 30 minutes. The row
holds ``session_data``; the runs are left where they are.

On SQLite always, and on PostgreSQL when ``IGNI_TEST_DATABASE_URL`` names
a server (``tests/storage_backends.py``).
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
from igni_core.core.db.urls import DatabaseUrl
from igni_core.core.memory.manager import StorageManager
from igni_core.core.session.persistence import SessionDataService, SessionPersistence
from igni_core.core.session.persistence.run_history import RunHistory
from igni_core.core.session.session_usage import SessionUsage

SESSION = "long-chat"
TURNS = 30
PROMPT = "You are igni. " * 1500


class RunsRead:
    """The session database, counting the runs each read brings back."""

    def __init__(self, db: Any) -> None:
        self._db = db
        self.runs = 0

    def __getattr__(self, name: str) -> Any:
        return getattr(self._db, name)

    async def get_session(self, **kwargs: Any) -> Any:
        found = await self._db.get_session(**kwargs)
        self.runs += len(getattr(found, "runs", None) or [])
        return found


def _turn(run_id: str) -> RunOutput:
    index = run_id.rsplit("-", 1)[-1]
    return RunOutput(
        run_id=run_id,
        agent_id="igni",
        session_id=SESSION,
        input=RunInput(input_content=f"question {index}"),
        messages=[
            Message(role="system", content=PROMPT),
            Message(role="user", content=f"question {index}"),
            Message(role="assistant", content=f"answer {index}"),
        ],
        content=f"answer {index}",
    )


@pytest.fixture
def settings(tmp_path: Path, database_url: DatabaseUrl) -> Settings:
    """A shared database prepared as ``igni migrate`` prepares it, the process signed in."""
    settings = Settings()
    settings.storage.data_dir = str(tmp_path / "data")
    settings.storage.database_url = database_url.url
    Database(database_url)
    SharedStorages.for_url(database_url).prepare(database_url)
    # A producer and runs of the test's own: a run's id is the runs table's key.
    producer = f"person:{uuid.uuid4().hex[:8]}"
    tenancy.use(lambda: Tenant(org="org-acme", producer=producer))
    return settings


@pytest.fixture
def run_ids() -> list[str]:
    prefix = uuid.uuid4().hex[:8]
    return [f"{prefix}-{i}" for i in range(TURNS)]


@pytest.fixture
async def db(settings: Settings, run_ids: list[str]) -> Any:
    """The session database a session would use, holding a chat of ``TURNS`` runs."""
    db = StorageManager.build_db(settings)
    now = int(time.time())
    await RunHistory(db).save(
        AgentSession(
            session_id=SESSION,
            agent_id="igni",
            runs=[_turn(run_id) for run_id in run_ids],
            session_data={"session_name": "Port lookup", "todos": ["keep me"]},
            created_at=now,
            updated_at=now,
        )
    )
    return db


async def _stored_runs(db: Any) -> list[str]:
    return [run.run_id for run in await RunHistory(db).top_level(SESSION)]


async def test_reading_a_key_reads_none_of_the_runs(db: Any) -> None:
    counted = RunsRead(db)

    found = await SessionDataService(counted, SESSION).read_key("todos", lambda raw: raw)

    assert found.value == ["keep me"]
    assert counted.runs == 0


async def test_writing_a_key_reads_none_of_the_runs_and_keeps_every_run(
    db: Any, run_ids: list[str]
) -> None:
    counted = RunsRead(db)

    written = await SessionDataService(counted, SESSION).write_key("plan", "ship it")

    assert written.ok
    assert counted.runs == 0
    stored = await db.get_session(session_id=SESSION, session_type=SessionType.AGENT)
    assert stored.session_data["plan"] == "ship it"
    assert stored.session_data["todos"] == ["keep me"], "the other keys stay"
    assert await _stored_runs(db) == run_ids, "every run stays"


async def test_a_model_call_s_usage_and_the_turn_s_name_read_none_of_the_runs(
    db: Any, run_ids: list[str]
) -> None:
    """What every model call and every turn ask of the session's row."""
    counted = RunsRead(db)
    persistence = SessionPersistence(counted, SESSION)

    recorded = await persistence.record_usage(run_ids[-1], input_tokens=120, output_tokens=8)
    name = await persistence.get_name()

    assert recorded.ok
    assert name == "Port lookup"
    assert counted.runs == 0
    assert await _stored_runs(db) == run_ids


async def test_writing_the_session_s_row_reads_none_of_the_runs(
    db: Any, run_ids: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every row write first reads the stored usage ledger, from the row alone."""
    SessionUsage.install()
    session = await db.get_session(session_id=SESSION, session_type=SessionType.AGENT, runs_limit=0)
    reads: list[int] = []
    # The write reads the stored row through the base class's own read (the one the usage
    # merge is patched onto), so that class is the one to watch.
    base = next(
        c for c in type(db).__mro__ if c.__name__ in ("AsyncSqliteDb", "AsyncPostgresDb")
    )
    get_session = base.get_session

    async def counted(self: Any, **kwargs: Any) -> Any:
        found = await get_session(self, **kwargs)
        runs = found.get("runs") if isinstance(found, dict) else getattr(found, "runs", None)
        reads.append(len(runs or []))
        return found

    with monkeypatch.context() as patch:
        patch.setattr(base, "get_session", counted)
        await db.upsert_session(session)

    assert reads == [0]
    assert await _stored_runs(db) == run_ids
