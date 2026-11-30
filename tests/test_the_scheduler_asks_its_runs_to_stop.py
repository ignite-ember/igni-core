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

from igni_core.core.scheduler.models import ScheduledTask
from igni_core.core.scheduler.run_handle import ScheduledRunHandle
from igni_core.core.scheduler.run_mode import TaskRunMode
from igni_core.core.scheduler.run_record import ScheduledRun
from igni_core.core.scheduler.runner import SchedulerRunner
from igni_core.core.scheduler.store import TaskStore
from tests.test_the_scheduler_follows_a_run_until_it_is_over import (
    _Launcher,
    _runner,
)


@pytest.fixture
def store(tmp_path: Path) -> TaskStore:
    return TaskStore(db_path=tmp_path / "state.db")


async def _due_task(store: TaskStore) -> ScheduledTask:
    """A task whose time has come, waiting for the poll to pick it up."""
    task = ScheduledTask.new("deploy", datetime.now() - timedelta(minutes=1))
    await store.add(task)
    return task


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


async def _working_run(store: TaskStore, launcher: _Launcher):
    await _due_task(store)
    runner = _runner(store, launcher, [])
    await runner._check_and_spawn()
    for _ in range(200):
        if launcher.runs:
            break
        await asyncio.sleep(0.01)
    return runner, launcher.runs[0]


async def test_a_working_run_is_asked_to_stop_when_the_scheduler_closes(store: TaskStore):
    launcher = _Launcher(hang=True)
    runner, run = await _working_run(store, launcher)

    await asyncio.wait_for(runner.aclose(), timeout=10)

    assert run.aborted == ["the scheduler stopped"]


async def test_a_run_that_is_over_is_not_asked_to_stop(store: TaskStore):
    launcher = _Launcher()
    task = await _due_task(store)
    runner = _runner(store, launcher, [])
    await runner._execute_task(task)

    await asyncio.wait_for(runner.aclose(), timeout=10)

    assert launcher.runs[0].aborted == []


async def test_a_run_that_waits_on_the_person_is_left_alone(store: TaskStore):
    launcher = _Launcher("waiting")
    task = await _due_task(store)
    runner = _runner(store, launcher, [])
    await runner._execute_task(task)

    await asyncio.wait_for(runner.aclose(), timeout=10)

    assert launcher.runs[0].aborted == []


async def test_a_run_that_will_not_stop_is_cancelled_all_the_same(store: TaskStore):
    class _StubbornLauncher:
        def __init__(self) -> None:
            self.run = _StubbornRun()

        async def launch(self, task) -> ScheduledRunHandle:
            return self.run

        async def adopt_unsettled(self) -> list[ScheduledRunHandle]:
            return []

    launcher = _StubbornLauncher()
    runner = SchedulerRunner(store, launcher=launcher)
    runner.RUN_STOP_TIMEOUT_SECONDS = 0.2
    await _due_task(store)
    await runner._check_and_spawn()
    for _ in range(200):
        if runner._active_handles:
            break
        await asyncio.sleep(0.01)

    await asyncio.wait_for(runner.aclose(), timeout=10)

    assert launcher.run.aborted == ["the scheduler stopped"]
    assert not runner._active_tasks
