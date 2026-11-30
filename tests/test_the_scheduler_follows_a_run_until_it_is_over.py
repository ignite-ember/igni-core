"""The scheduler starts each run through its launcher and settles the task when the run is over.

A run that pauses on the person stops holding the scheduler: the next
occurrence of a recurring task is made at once, and the task is settled
when the run is answered or gives up. A run a previous process left is
picked up again. Driven here through a launcher whose runs the test moves.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from igni_core.core.scheduler.launcher import ScheduledRunLauncher
from igni_core.core.scheduler.models import ScheduledTask, TaskStatus
from igni_core.core.scheduler.run_event import ScheduledRunEvent
from igni_core.core.scheduler.run_handle import ScheduledRunHandle
from igni_core.core.scheduler.run_outcome import RunOutcome
from igni_core.core.scheduler.run_record import ScheduledRun
from igni_core.core.scheduler.runner import SchedulerRunner
from igni_core.core.scheduler.store import TaskStore


class _Run(ScheduledRunHandle):
    def __init__(self, task: ScheduledTask, first: RunOutcome, *, hang: bool = False) -> None:
        self._run = ScheduledRun.fire(
            task_id=task.series_id,
            occurrence_id=task.id,
            session_id=f"s-{task.id}",
            title=task.description,
            mode=task.permission_mode,
        )
        self._first = first
        self._hang = hang
        self.answer: asyncio.Future[ScheduledRun] = asyncio.get_running_loop().create_future()
        self.aborted: list[str] = []

    @property
    def run(self) -> ScheduledRun:
        return self._run

    async def first_stop(self) -> ScheduledRun:
        if self._hang:
            await asyncio.Event().wait()
        if self._first is RunOutcome.WAITING:
            self._run = self._run.model_copy(update={"outcome": RunOutcome.WAITING})
        else:
            self._run = self._run.ended(self._first, "first")
        return self._run

    async def settled(self) -> ScheduledRun:
        self._run = await self.answer
        return self._run

    async def abort(self, reason: str) -> ScheduledRun:
        self.aborted.append(reason)
        self._run = self._run.ended(RunOutcome.FAILED, reason)
        return self._run


class _Launcher(ScheduledRunLauncher):
    def __init__(self, first: RunOutcome = RunOutcome.SUCCEEDED, *, hang: bool = False) -> None:
        self.first = first
        self.hang = hang
        self.runs: list[_Run] = []
        self.left: list[ScheduledRunHandle] = []
        self.refuse = ""

    async def launch(self, task: ScheduledTask) -> ScheduledRunHandle:
        if self.refuse:
            raise RuntimeError(self.refuse)
        run = _Run(task, self.first, hang=self.hang)
        self.runs.append(run)
        return run

    async def adopt_unsettled(self) -> list[ScheduledRunHandle]:
        return self.left


@pytest.fixture
def store(tmp_path: Path) -> TaskStore:
    return TaskStore(db_path=tmp_path / "state.db")


def _runner(store: TaskStore, launcher: _Launcher, events: list[tuple[str, ScheduledRunEvent]]):
    return SchedulerRunner(
        store,
        launcher=launcher,
        on_task_started=lambda e: events.append(("started", e)),
        on_task_completed=lambda e: events.append(("completed", e)),
        task_timeout=5,
    )


async def _settled(runner: SchedulerRunner) -> None:
    for _ in range(200):
        if not runner._active_tasks:
            return
        await asyncio.sleep(0.01)


async def _task(store: TaskStore, recurrence: str = "") -> ScheduledTask:
    """A due task, picked up: running, as the poll leaves it before the run starts."""
    task = ScheduledTask.new("deploy", datetime.now() - timedelta(minutes=1), recurrence)
    await store.add(task)
    await store.update_status(task.id, TaskStatus.running)
    return task


def test_a_runner_needs_a_launcher_or_a_function(store: TaskStore) -> None:
    with pytest.raises(ValueError):
        SchedulerRunner(store)


async def test_a_run_that_ends_settles_its_task_and_tells_both_listeners(store: TaskStore) -> None:
    events: list[tuple[str, ScheduledRunEvent]] = []
    task = await _task(store)
    runner = _runner(store, _Launcher(), events)

    await runner._execute_task(task)

    assert [(k, e.session_id, e.outcome) for k, e in events] == [
        ("started", f"s-{task.id}", RunOutcome.RUNNING),
        ("completed", f"s-{task.id}", RunOutcome.SUCCEEDED),
    ]
    assert events[1][1].run_id and events[1][1].fired_at is not None
    done = await store.get(task.id)
    assert done is not None and (done.status, done.result) == (TaskStatus.completed, "first")


async def test_a_run_that_waits_makes_the_next_occurrence_and_settles_later(
    store: TaskStore,
) -> None:
    events: list[tuple[str, ScheduledRunEvent]] = []
    launcher = _Launcher(RunOutcome.WAITING)
    task = await _task(store, "every 1 days")
    runner = _runner(store, launcher, events)

    await runner._execute_task(task)

    assert [k for k, _ in events] == ["started"], "not over yet"
    assert (await store.get(task.id)).status is TaskStatus.running  # type: ignore[union-attr]
    pending = [t for t in await store.get_all() if t.id != task.id]
    assert [(t.series_id, t.status) for t in pending] == [(task.series_id, TaskStatus.pending)]

    (run,) = launcher.runs
    run.answer.set_result(run.run.ended(RunOutcome.GAVE_UP, "nobody answered"))
    await _settled(runner)

    assert [(k, e.outcome) for k, e in events][-1] == ("completed", RunOutcome.GAVE_UP)
    gave_up = await store.get(task.id)
    assert gave_up is not None and (gave_up.status, gave_up.error) == (
        TaskStatus.failed,
        "nobody answered",
    )
    assert len(await store.get_all(include_done=True)) == 2, "no second one when it settles"


async def test_a_waiting_run_does_not_hold_the_next_task(store: TaskStore) -> None:
    launcher = _Launcher(RunOutcome.WAITING)
    first = ScheduledTask.new("one", datetime.now() - timedelta(minutes=1))
    second = ScheduledTask.new("two", datetime.now() - timedelta(minutes=1))
    for t in (first, second):
        await store.add(t)
    runner = _runner(store, launcher, [])

    await runner._check_and_spawn()
    for _ in range(200):
        if len(launcher.runs) == 2:
            break
        await asyncio.sleep(0.01)

    assert {r.run.occurrence_id for r in launcher.runs} == {first.id, second.id}
    runner.stop()


async def test_a_run_that_cannot_start_fails_its_task_and_keeps_the_schedule(
    store: TaskStore,
) -> None:
    events: list[tuple[str, ScheduledRunEvent]] = []
    launcher = _Launcher()
    launcher.refuse = "the organisation's policy closed the gate"
    task = await _task(store, "every 1 days")

    await _runner(store, launcher, events)._execute_task(task)

    assert [(k, e.outcome, e.session_id) for k, e in events] == [
        ("completed", RunOutcome.FAILED, "")
    ]
    failed = await store.get(task.id)
    assert failed is not None and failed.error == "the organisation's policy closed the gate"
    assert len(await store.get_all(include_done=True)) == 2, "the next occurrence is made"


async def test_a_run_past_its_timeout_is_stopped_and_failed(store: TaskStore) -> None:
    launcher = _Launcher(hang=True)
    task = await _task(store)
    runner = _runner(store, launcher, [])
    runner._task_timeout = 0.05

    await runner._execute_task(task)

    assert launcher.runs[0].aborted == ["Task timed out after 0s"]
    failed = await store.get(task.id)
    assert failed is not None and failed.status is TaskStatus.failed


async def test_a_cancel_while_the_run_waits_is_kept_and_the_series_stops(store: TaskStore) -> None:
    events: list[tuple[str, ScheduledRunEvent]] = []
    launcher = _Launcher(RunOutcome.WAITING)
    task = await _task(store, "every 1 days")
    runner = _runner(store, launcher, events)
    await runner._execute_task(task)

    assert await store.cancel(task.id) is TaskStatus.running
    (run,) = launcher.runs
    run.answer.set_result(run.run.ended(RunOutcome.SUCCEEDED, "done"))
    await _settled(runner)

    assert {t.status for t in await store.get_all(include_done=True)} == {TaskStatus.cancelled}
    assert [k for k, _ in events] == ["started"], "a cancelled task's end is not announced"


async def test_runs_left_by_a_previous_process_are_settled_or_followed(store: TaskStore) -> None:
    events: list[tuple[str, ScheduledRunEvent]] = []
    dead_task, waiting_task = await _task(store, "every 1 days"), await _task(store)
    launcher = _Launcher()
    dead = _Run(dead_task, RunOutcome.FAILED)
    dead._run = dead.run.ended(RunOutcome.FAILED, "igni stopped before the run finished.")
    waiting = _Run(waiting_task, RunOutcome.WAITING)
    waiting._run = waiting.run.model_copy(update={"outcome": RunOutcome.WAITING})
    gone = _Run(ScheduledTask.new("gone", datetime.now()), RunOutcome.FAILED)
    launcher.left = [dead, waiting, gone]
    runner = _runner(store, launcher, events)

    await runner._adopt_unsettled()

    assert (await store.get(dead_task.id)).status is TaskStatus.failed  # type: ignore[union-attr]
    series = [
        t for t in await store.get_all(include_done=True) if t.series_id == dead_task.series_id
    ]
    assert len(series) == 2, "a run that died gets its next occurrence"
    assert (await store.get(waiting_task.id)).status is TaskStatus.running  # type: ignore[union-attr]
    waiting.answer.set_result(waiting.run.ended(RunOutcome.SUCCEEDED, "answered"))
    await _settled(runner)
    assert (await store.get(waiting_task.id)).status is TaskStatus.completed  # type: ignore[union-attr]
    assert [e.task_id for k, e in events if k == "completed"] == [dead_task.id, waiting_task.id]


async def test_an_adoption_that_fails_leaves_the_runner_polling(store: TaskStore) -> None:
    class _Broken(_Launcher):
        async def adopt_unsettled(self) -> list[ScheduledRunHandle]:
            raise RuntimeError("database away")

    runner = _runner(store, _Broken(), [])
    await runner._adopt_unsettled()  # logged, not raised
