"""A workflow run is read back from the session's stored log by the igni that comes after.

A run's records reach the session's event log as they are pushed, and
the log is kept with the session: in SQLite on the desktop, in the shared
PostgreSQL in the cloud. An igni that restarted (a VM put away and woken)
reads the session's log back and answers ``get_workflow_run`` and
``list_workflow_events`` from it, with the numbers the pushes carried.

On SQLite always, and on PostgreSQL when ``IGNI_TEST_DATABASE_URL`` names
a server (``tests/storage_backends.py``).
"""

from __future__ import annotations

import time
import uuid
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from agno.session.agent import AgentSession

from igni_core.backend.schemas_workflow_events import WorkflowEventRecord
from igni_core.backend.schemas_workflow_runs import WorkflowEventsRequest
from igni_core.backend.workflow_run_registry import WorkflowRunRegistry
from igni_core.backend.workflow_runner import WorkflowRunner
from igni_core.core.activity import BackgroundTasks
from igni_core.core.config.group_policy.gate import RunGate
from igni_core.core.config.settings import Settings
from igni_core.core.db.database import Database
from igni_core.core.db.providers import SharedStorages
from igni_core.core.db.scope import Tenant, tenancy
from igni_core.core.db.urls import DatabaseUrl
from igni_core.core.memory.manager import StorageManager
from igni_core.core.session.event_log import SessionEventLog
from igni_core.core.session.event_log_schema import WorkflowEventDraft
from igni_core.core.session.persistence import SessionPersistence
from igni_core.core.session.persistence.run_history import RunHistory

SESSION = "chat-with-a-workflow"
T0 = 1_765_000_000_000


@pytest.fixture
def settings(tmp_path: Path, database_url: DatabaseUrl) -> Settings:
    """A shared database prepared as ``igni migrate`` prepares it, the process signed in."""
    settings = Settings()
    settings.storage.data_dir = str(tmp_path / "data")
    settings.storage.database_url = database_url.url
    Database(database_url)
    SharedStorages.for_url(database_url).prepare(database_url)
    producer = f"person:{uuid.uuid4().hex[:8]}"
    tenancy.use(lambda: Tenant(org="org-acme", producer=producer))
    return settings


@pytest.fixture
async def db(settings: Settings) -> Any:
    db = StorageManager.build_db(settings)
    now = int(time.time())
    await RunHistory(db).save(
        AgentSession(session_id=SESSION, agent_id="igni", created_at=now, updated_at=now)
    )
    return db


class _Session:
    """What the reader reads of a session: its id and its log."""

    def __init__(self, persistence: SessionPersistence) -> None:
        self.session_id = SESSION
        self.event_log_store = SessionEventLog(persist_ref=lambda: persistence)

    @property
    def event_log(self) -> list[Any]:
        return self.event_log_store.events


def _runner() -> WorkflowRunner:
    return WorkflowRunner(
        discovery=MagicMock(),
        runtime=MagicMock(),
        push=MagicMock(),
        registry=WorkflowRunRegistry(tasks=BackgroundTasks.shared()),
        gate=RunGate(),
    )


def _record(type_: str, run_seq: int, **payload: Any) -> WorkflowEventRecord:
    return WorkflowEventRecord(
        workflow_run_id="wf_1",
        name="nightly",
        ts=T0 + run_seq,
        seq=run_seq - 1,
        run_seq=run_seq,
        type=type_,
        payload=payload,
    )


async def test_a_run_is_read_back_from_the_stored_log_after_a_restart(db: Any) -> None:
    before = _Session(SessionPersistence(db, SESSION))
    for record in (
        _record("workflow_started", 1, args={"branch": "main"}),
        _record("phase_started", 2, phase_id="p1", title="Prepare"),
        _record("agent_started", 3, id="req_a", label="triage", phase_id="p1"),
    ):
        appended = await before.event_log_store.append(WorkflowEventDraft(payload=record))
        assert appended.persisted, appended.error

    # The igni after the restart: a new session object, the log read from the database.
    persistence = SessionPersistence(db, SESSION)
    after = _Session(persistence)
    after.event_log_store.restore(await persistence.load_event_log())

    run = _runner().read_run(session=after, workflow_run_id="wf_1")  # type: ignore[arg-type]
    page = _runner().read_events(
        session=after,  # type: ignore[arg-type]
        request=WorkflowEventsRequest(workflow_run_id="wf_1", since=1),
    )

    assert (run.state, run.args, run.last_seq) == ("interrupted", {"branch": "main"}, 3)
    assert [(c.label, c.state) for c in run.agent_calls] == [("triage", "running")]
    assert [(e.type, e.run_seq) for e in page.events] == [
        ("phase_started", 2),
        ("agent_started", 3),
    ]
