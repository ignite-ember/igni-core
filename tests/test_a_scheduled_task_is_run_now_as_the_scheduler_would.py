"""``run_scheduled_task`` runs a stored task at once, with everything the task carries.

The run is one more occurrence of the task, so it keeps its workflow, input,
secrets, mode and retries and is listed with its other runs, and the task's own
next time stays. Called through the real dispatch table; the runs go through
the backend the app builds (``scheduled_run_rig``).
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from igni_core.backend.server_scheduler import SchedulerController
from igni_core.core.config.models import ModelRegistry
from igni_core.core.scheduler.models import ScheduledTask, TaskStatus
from igni_core.core.scheduler.run_mode import TaskRunMode
from igni_core.core.scheduler.run_outcome import RunOutcome
from igni_core.core.scheduler.store import TaskStore
from igni_core.core.shell_secrets.use_report import SecretUseReporter
from igni_core.protocol.rpc import RpcMethod
from tests.rpc_tables import rpc_table_for
from tests.scheduled_run_rig import Brain, Rig, ScriptedModel, calm_safety_model


def _nightly(**kw: Any) -> ScheduledTask:
    return ScheduledTask.new(
        "Nightly", datetime.now() + timedelta(hours=6), recurrence="every 1 days", **kw
    )


def _controller(tmp_path: Path, closed: str = "") -> SchedulerController:
    session = SimpleNamespace(project_dir=str(tmp_path))
    return SchedulerController(session, None, gate=SimpleNamespace(reason=closed))  # type: ignore[arg-type]


# ── The occurrence ───────────────────────────────────────────────


def test_the_occurrence_keeps_the_task_s_settings_and_none_of_its_timing() -> None:
    task = _nightly(
        time_zone="Asia/Tokyo",
        workflow="tally",
        workflow_args={"items": [1]},
        retries=2,
        secrets=["QA_A"],
        permission_mode=TaskRunMode.AUTO,
    )
    now = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)

    run = task.once_more(now)

    kept = {"description", "time_zone", "workflow", "workflow_args", "retries", "secrets"}
    kept |= {"permission_mode", "series_id"}
    assert run.model_dump(include=kept) == task.model_dump(include=kept)
    assert run.id != task.id and run.status is TaskStatus.pending
    assert run.due == now and run.scheduled_at == datetime(2026, 12, 23, 21, 0)
    assert (run.recurrence, run.attempt, run.retry_of) == ("", 0, "")


# ── The store ────────────────────────────────────────────────────


async def test_the_task_s_own_next_time_stays(tmp_path: Path) -> None:
    store = TaskStore(project_dir=tmp_path)
    task = _nightly()
    await store.add(task)

    run = await _controller(tmp_path).run_now(task.id)

    assert await store.get(task.id) == task
    assert [t.id for t in await store.get_due_tasks()] == [run.id]


@pytest.mark.parametrize("status", [TaskStatus.completed, TaskStatus.failed, TaskStatus.cancelled])
async def test_a_finished_task_is_run_again(tmp_path: Path, status: TaskStatus) -> None:
    store = TaskStore(project_dir=tmp_path)
    task = ScheduledTask.new("Once", datetime.now() - timedelta(hours=1))
    await store.add(task)
    await store.update_status(task.id, status)

    run = await _controller(tmp_path).run_now(task.id)

    assert run.series_id == task.series_id
    assert [t.id for t in await store.get_due_tasks()] == [run.id]


async def test_a_second_press_while_one_is_due_or_running_adds_nothing(tmp_path: Path) -> None:
    store = TaskStore(project_dir=tmp_path)
    task = _nightly()
    await store.add(task)
    controller = _controller(tmp_path)
    run = await controller.run_now(task.id)

    with pytest.raises(ValueError, match="already due or running"):
        await controller.run_now(task.id)
    await store.update_status(run.id, TaskStatus.running)
    with pytest.raises(ValueError, match="already due or running"):
        await controller.run_now(task.id)

    assert len(await store.get_all(include_done=True)) == 2
    await store.update_status(run.id, TaskStatus.completed)
    assert (await controller.run_now(task.id)).id not in (task.id, run.id)


async def test_two_presses_at_once_start_one_run(tmp_path: Path) -> None:
    store = TaskStore(project_dir=tmp_path)
    task = _nightly()
    await store.add(task)

    # Two windows: each session has a controller of its own over the one store.
    answers = await asyncio.gather(
        *(_controller(tmp_path).run_now(task.id) for _ in range(5)), return_exceptions=True
    )

    started = [a for a in answers if isinstance(a, ScheduledTask)]
    assert len(started) == 1
    assert all("already due or running" in str(a) for a in answers if a not in started)
    assert [t.id for t in await store.get_due_tasks()] == [started[0].id]


async def test_a_backend_that_may_not_run_says_why_and_adds_nothing(tmp_path: Path) -> None:
    store = TaskStore(project_dir=tmp_path)
    task = _nightly()
    await store.add(task)

    with pytest.raises(ValueError, match="the licence has ended"):
        await _controller(tmp_path, "the licence has ended").run_now(task.id)

    assert await store.get_all() == [task]


async def test_a_finished_task_s_secrets_are_reported_in_use_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    told: list[Any] = []
    monkeypatch.setattr(SecretUseReporter, "scheduled_tasks", lambda self, uses: told.append(uses))
    store = TaskStore(project_dir=tmp_path)
    task = ScheduledTask.new("Once", datetime.now() - timedelta(hours=1), secrets=["QA_A"])
    await store.add(task)
    await store.update_status(task.id, TaskStatus.completed)

    await _controller(tmp_path).run_now(task.id)

    assert [list(uses) for uses in told] == [[("Once", ["QA_A"])]]


async def test_another_task_running_does_not_hold_it(tmp_path: Path) -> None:
    store = TaskStore(project_dir=tmp_path)
    task, other = _nightly(), _nightly()
    await store.add(task)
    await store.add(other)
    await store.update_status(other.id, TaskStatus.running)

    assert (await _controller(tmp_path).run_now(task.id)).series_id == task.series_id


async def test_an_unknown_task_is_refused_by_its_id(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="no scheduled task 'nope'"):
        await _controller(tmp_path).run_now("nope")


# ── The run, through the RPC ─────────────────────────────────────


@pytest.fixture
def brain(monkeypatch: pytest.MonkeyPatch) -> Brain:
    brain = Brain()
    monkeypatch.setattr(ModelRegistry, "get_model", lambda self, name=None: ScriptedModel(brain))
    monkeypatch.setattr(ModelRegistry, "get_context_window", lambda self, name=None: 200_000)
    calm_safety_model(monkeypatch)
    return brain


@pytest.fixture
async def rig(tmp_path: Path, brain: Brain):
    rig = Rig(tmp_path)
    workflows = rig.project / ".igni" / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "tally.mjs").write_text(
        'export const meta = { name: "tally", description: "Adds up" }\n'
        "return { total: args.items.reduce((a, b) => a + b, 0) }\n"
    )
    await rig.start()
    try:
        yield rig
    finally:
        await rig.stop()


async def _run_over_rpc(rig: Rig, task: ScheduledTask) -> ScheduledTask:
    table = rpc_table_for(rig.backend, rig.windows)
    return await table[RpcMethod.RUN_SCHEDULED_TASK]({"task_id": task.id})


async def test_a_workflow_task_runs_its_workflow_at_once_and_is_listed_with_its_runs(
    rig: Rig,
) -> None:
    task = _nightly(workflow="tally", workflow_args={"items": [1, 2, 3]})
    await rig.tasks.add(task)

    occurrence = await _run_over_rpc(rig, task)
    run = await rig.run_of(occurrence)

    assert run.detail == '{"total": 6}' and run.workflow_run_id
    assert run.session_id != rig.backend.session.session_id
    assert [r.occurrence_id for r in await rig.log.for_task(task.id)] == [occurrence.id]
    waiting = await rig.tasks.get(task.id)
    assert waiting is not None and (waiting.status, waiting.due) == (TaskStatus.pending, task.due)


async def test_a_task_limited_to_a_secret_the_vm_lacks_fails_instead_of_running_with_all(
    rig: Rig,
) -> None:
    task = _nightly(secrets=["QA_GONE"])
    await rig.tasks.add(task)

    run = await rig.run_of(await _run_over_rpc(rig, task), RunOutcome.FAILED)

    assert "QA_GONE" in run.detail
