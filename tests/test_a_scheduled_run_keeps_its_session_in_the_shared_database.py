"""A scheduled run's session and record live in the cloud's shared database too.

On a cloud VM the same scheduler runs, its tasks, its runs' lines and every
run session in the shared database (SQLite here, PostgreSQL when
``IGNI_TEST_DATABASE_URL`` names one — the ``test-postgres`` job), scoped to
the signed-in producer. The run, its approval and its record behave as on
the desktop, and another producer sees none of them.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from click.testing import CliRunner

from igni_core.cli.migrate import migrate
from igni_core.core.config.models import ModelRegistry
from igni_core.core.db.locator import StorageLocator
from igni_core.core.db.scope import Tenant, tenancy
from igni_core.core.db.urls import DatabaseUrl
from igni_core.core.scheduler.run_outcome import RunOutcome
from igni_core.core.scheduler.run_store import RunLog
from igni_core.core.scheduler.store import TaskStore
from igni_core.protocol import messages as msg
from tests.scheduled_run_rig import Brain, Rig, ScriptedModel


@pytest.fixture
def shared(database_url: DatabaseUrl, tmp_path: Path, monkeypatch) -> DatabaseUrl:
    """A shared database prepared as the cloud's is, the process on it as ``person:ada``."""
    prepared = CliRunner().invoke(
        migrate, ["--database-url", database_url.url, "--project-dir", str(tmp_path)]
    )
    assert prepared.exit_code == 0, prepared.output
    monkeypatch.setenv("IGNI_DATABASE_URL", database_url.url)
    tenancy.use(lambda: Tenant(org="acme", producer="person:ada"))
    return database_url


async def test_a_run_its_approval_and_its_record_live_in_the_shared_database(
    shared: DatabaseUrl, tmp_path: Path, monkeypatch
) -> None:
    brain = Brain()
    monkeypatch.setattr(ModelRegistry, "get_model", lambda self, name=None: ScriptedModel(brain))
    monkeypatch.setattr(ModelRegistry, "get_context_window", lambda self, name=None: 200_000)
    rig = await Rig(tmp_path).start()
    try:
        assert rig.settings.storage.database_url == shared.url
        task = await rig.schedule("deploy the site")

        waiting = await rig.run_of(task, RunOutcome.WAITING)
        (requirement_id,) = rig.waiting(waiting.session_id)
        answer = msg.HITLResponse(
            id="h-1", requirement_id=requirement_id, action="confirm", session_id=waiting.session_id
        )
        await asyncio.wait_for(rig.send(answer), 20)
        done = await rig.run_of(task)

        assert done.session_id == waiting.session_id and done.detail == "Deployed."
        listed = {s.session_id: s for s in (await rig.backend.list_sessions()).sessions}
        assert listed[done.session_id].scheduled_task_id == task.series_id

        project = StorageLocator.current().project_database(rig.project)
        assert project.url == shared, "the shared database, not a file of the project"
        (line,) = await RunLog(db=project).for_task(task.series_id)
        assert line.outcome is RunOutcome.SUCCEEDED

        tenancy.use(lambda: Tenant(org="acme", producer="person:bob"))
        other = StorageLocator.current().project_database(rig.project)
        assert await RunLog(db=other).for_task(task.series_id) == []
        assert await TaskStore(db=other).get(task.id) is None
    finally:
        tenancy.use(lambda: Tenant(org="acme", producer="person:ada"))
        await rig.stop()
