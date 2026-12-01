"""A scheduler that shuts down asks its runs to stop before it closes the loop.

The runs are asked, not cancelled: a cancellation inside a database call
leaves SQLAlchemy's shielded close of the aiosqlite connection waiting on
a worker that will never answer, and the event loop then cannot close —
the backend's shutdown hung there. A run that will not stop is cancelled
all the same, and a run that waits on the person is left alone: it waits
in its session, and the person is the one who answers it.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from igni_core.core.scheduler.launcher import ScheduledRunLauncher
from igni_core.core.scheduler.models import ScheduledTask
from igni_core.core.scheduler.run_handle import ScheduledRunHandle
from igni_core.core.scheduler.run_mode import TaskRunMode
from igni_core.core.scheduler.run_outcome import RunOutcome
from igni_core.core.scheduler.run_record import ScheduledRun
from igni_core.core.scheduler.runner import SchedulerRunner
from igni_core.core.scheduler.store import TaskStore
from tests.test_the_scheduler_follows_a_run_until_it_is_over import (
    _runner,
)


@pytest.fixture
def store(tmp_path: Path) -> TaskStore:
    return TaskStore(db_path=tmp_path / "state.db")


async def _due_task(store: TaskStore, recurrence: str = "") -> ScheduledTask:
    """A task whose time has come, waiting for the poll to pick it up."""
    task = ScheduledTask.new("deploy", datetime.now() - timedelta(minutes=1), recurrence)
    await store.add(task)
    return task


class _Working(ScheduledRunHandle):
    """A run that works until it is asked to stop."""

    def __init__(self, task: ScheduledTask) -> None:
        self._run = ScheduledRun.fire(
            task_id=task.series_id,
            occurrence_id=task.id,
            session_id=f"s-{task.id}",
            title=task.description,
            mode=task.permission_mode,
        )
        self._stop = asyncio.Event()
        self.aborted: list[str] = []

    @property
    def run(self) -> ScheduledRun:
        return self._run

    async def first_stop(self) -> ScheduledRun:
        await self._stop.wait()
        return self._run

    async def settled(self) -> ScheduledRun:
        await self._stop.wait()
        return self._run

    async def abort(self, reason: str) -> ScheduledRun:
        self.aborted.append(reason)
        self._stop.set()
        self._run = self._run.ended(RunOutcome.FAILED, reason)
        return self._run


class _WorkingLauncher(ScheduledRunLauncher):
    """A launcher whose runs work until they are asked to stop."""

    def __init__(self) -> None:
        self.runs: list[_Working] = []

    async def launch(self, task: ScheduledTask) -> ScheduledRunHandle:
        run = _Working(task)
        self.runs.append(run)
        return run

    async def adopt_unsettled(self) -> list[ScheduledRunHandle]:
        return []


class _StubbornRun(ScheduledRunHandle):
    """A run whose stop never answers."""

    def __init__(self) -> None:
        self._run = ScheduledRun.fire(
            task_id="s",
            occurrence_id="o",
            session_id="sess",
            title="deploy",
            mode=TaskRunMode.ASK,
        )
        self.aborted: list[str] = []

    @property
    def run(self) -> ScheduledRun:
        return self._run

    async def first_stop(self) -> ScheduledRun:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async def settled(self) -> ScheduledRun:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async def abort(self, reason: str) -> ScheduledRun:
        self.aborted.append(reason)
        await asyncio.Event().wait()
        raise AssertionError("unreachable")


def _runner_over(store: TaskStore, launcher: ScheduledRunLauncher) -> SchedulerRunner:
    """A runner that gives up quickly, so a test does not wait for it."""
    runner = _runner(store, launcher, [])  # type: ignore[arg-type]
    runner.CLOSE_TIMEOUT_SECONDS = 0.5
    return runner


async def _wait_for_a_run(runner: SchedulerRunner) -> None:
    for _ in range(200):
        if runner._active_handles:
            return
        await asyncio.sleep(0.01)


async def test_a_working_run_is_asked_to_stop_when_the_scheduler_closes(store: TaskStore):
    launcher = _WorkingLauncher()
    runner = _runner_over(store, launcher)
    await _due_task(store)
    await runner._check_and_spawn()
    await _wait_for_a_run(runner)

    await asyncio.wait_for(runner.aclose(), timeout=10)

    assert launcher.runs[0].aborted == ["the scheduler stopped"]


async def test_a_run_that_is_over_is_not_asked_to_stop(store: TaskStore):
    launcher = _WorkingLauncher()
    runner = _runner_over(store, launcher)
    task = await _due_task(store)
    run = _Working(task)
    run._run = run._run.ended(RunOutcome.SUCCEEDED, "done")
    launcher.runs.append(run)
    runner._active_handles.add(run)

    await asyncio.wait_for(runner.aclose(), timeout=10)

    assert run.aborted == []


async def test_a_run_that_waits_on_the_person_is_left_alone(store: TaskStore):
    launcher = _WorkingLauncher()
    runner = _runner_over(store, launcher)
    task = await _due_task(store)
    run = _Working(task)
    run._run = run._run.model_copy(update={"outcome": RunOutcome.WAITING})
    launcher.runs.append(run)
    runner._active_handles.add(run)

    await asyncio.wait_for(runner.aclose(), timeout=10)

    assert run.aborted == [], "the person answers this one, not the scheduler"


async def test_a_run_that_will_not_stop_is_cancelled_all_the_same(store: TaskStore):
    class _StubbornLauncher(ScheduledRunLauncher):
        def __init__(self) -> None:
            self.run = _StubbornRun()

        async def launch(self, task) -> ScheduledRunHandle:
            return self.run

        async def adopt_unsettled(self) -> list[ScheduledRunHandle]:
            return []

    launcher = _StubbornLauncher()
    runner = _runner_over(store, launcher)
    await _due_task(store)
    await runner._check_and_spawn()
    await _wait_for_a_run(runner)

    await asyncio.wait_for(runner.aclose(), timeout=10)

    assert launcher.run.aborted == ["the scheduler stopped"]
    assert not runner._active_tasks


async def test_a_recurring_task_gets_its_next_occurrence_when_the_scheduler_closes(
    store: TaskStore,
):
    launcher = _WorkingLauncher()
    runner = _runner_over(store, launcher)
    task = await _due_task(store, "every 1 days")
    await runner._check_and_spawn()
    await _wait_for_a_run(runner)

    await asyncio.wait_for(runner.aclose(), timeout=10)

    others = [t for t in await store.get_all() if t.id != task.id]
    assert len(others) == 1, "the schedule comes round again"
    assert others[0].recurrence == "every 1 days"
