"""A host may hold due scheduled runs: they wait, pending and unwoken, and run once released.

A cloud VM whose person must sign in again holds them
(:class:`~igni_core.core.scheduler.signals.SchedulerSignals`) instead of
letting each fail with "needs sign-in"; the scheduler reports what is
pending and waiting, and says how every run ended.
"""

import asyncio
from datetime import datetime, timedelta

import pytest

from igni_core.core.activity import ActivityRegistry
from igni_core.core.db.database import Database
from igni_core.core.scheduler.models import ScheduledTask, TaskStatus
from igni_core.core.scheduler.runner import SchedulerRunner
from igni_core.core.scheduler.signals import SchedulerSignals
from igni_core.core.scheduler.store import TaskStore


@pytest.fixture
def store(tmp_path) -> TaskStore:
    return TaskStore(db=Database(tmp_path / "state.db"))


async def _due(store: TaskStore, description: str = "nightly report") -> ScheduledTask:
    task = ScheduledTask.new(
        description=description, scheduled_at=datetime.now() - timedelta(minutes=1)
    )
    await store.add(task)
    return task


async def _until(predicate, timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not await predicate():
        assert asyncio.get_running_loop().time() < deadline, "never came"
        await asyncio.sleep(0.02)


class TestHeld:
    async def test_a_due_run_stays_pending_unrun_and_unwoken(self, store):
        task = await _due(store)
        ran: list[str] = []

        async def execute(description: str) -> str:
            ran.append(description)
            return "done"

        SchedulerSignals.shared().hold("needs sign-in")
        runner = SchedulerRunner(store=store, execute_fn=execute)

        await runner._check_and_spawn()

        assert ran == []
        assert (await store.get(task.id)).status == TaskStatus.pending
        assert ActivityRegistry.shared().wake_at() is None
        assert (SchedulerSignals.shared().pending, SchedulerSignals.shared().waiting) == (True, 1)

    async def test_releasing_runs_what_waited(self, store):
        task = await _due(store)
        signals = SchedulerSignals.shared()
        signals.hold("needs sign-in")
        runner = SchedulerRunner(store=store, execute_fn=lambda _d: _done(), poll_interval=30)
        runner.start()
        try:
            await _until(lambda: _is(signals.waiting == 1))

            signals.release()

            await _until(lambda: _status_is(store, task.id, TaskStatus.completed))
        finally:
            await runner.aclose()
        assert signals.waiting == 0

    async def test_a_held_recurring_task_catches_up_once_on_release(self, store):
        ran: list[str] = []
        task = ScheduledTask.new(
            "nightly report", datetime.now() - timedelta(minutes=1), "every 1 days"
        )
        await store.add(task)

        async def execute(description: str) -> str:
            ran.append(description)
            return "done"

        signals = SchedulerSignals.shared()
        signals.hold("needs sign-in")
        runner = SchedulerRunner(store=store, execute_fn=execute, poll_interval=30)
        runner.start()
        try:
            await _until(lambda: _is(signals.waiting == 1))

            signals.release()

            await _until(lambda: _series_has(store, task.series_id, 2))
        finally:
            await runner.aclose()

        assert ran == ["nightly report"], "one catch-up run, not one per missed day"

    async def test_a_task_not_yet_due_is_pending_but_nothing_waits(self, store):
        await store.add(
            ScheduledTask.new(description="later", scheduled_at=datetime.now() + timedelta(hours=1))
        )
        SchedulerSignals.shared().hold("needs sign-in")

        await SchedulerRunner(store=store, execute_fn=lambda _d: _done())._check_and_spawn()

        assert (SchedulerSignals.shared().pending, SchedulerSignals.shared().waiting) == (True, 0)
        assert ActivityRegistry.shared().wake_at() is None


class TestNotHeld:
    async def test_a_due_run_runs_and_its_wake_is_published(self, store):
        later = ScheduledTask.new(
            description="later", scheduled_at=datetime.now() + timedelta(hours=1)
        )
        await store.add(later)

        await SchedulerRunner(store=store, execute_fn=lambda _d: _done())._check_and_spawn()

        assert ActivityRegistry.shared().wake_at() is not None
        assert (SchedulerSignals.shared().pending, SchedulerSignals.shared().waiting) == (True, 0)

    async def test_nothing_pending_is_said(self, store):
        SchedulerSignals.shared().report(pending=True, waiting=0)

        await SchedulerRunner(store=store, execute_fn=lambda _d: _done())._check_and_spawn()

        assert SchedulerSignals.shared().pending is False


class TestHowARunEnded:
    async def test_success_and_failure_are_both_said(self, store):
        ended: list[bool] = []
        SchedulerSignals.shared().on_ran(ended.append)

        async def boom(_d: str) -> str:
            raise RuntimeError("no credential")

        for execute in (lambda _d: _done(), boom):
            task = await _due(store)
            await store.update_status(task.id, TaskStatus.running)
            await SchedulerRunner(store=store, execute_fn=execute)._execute_task(task)

        assert ended == [True, False]

    async def test_a_run_cancelled_while_it_ran_says_nothing(self, store):
        ended: list[bool] = []
        SchedulerSignals.shared().on_ran(ended.append)
        task = await _due(store)
        await store.update_status(task.id, TaskStatus.running)

        async def cancelled_meanwhile(_d: str) -> str:
            await store.update_status(task.id, TaskStatus.cancelled)
            return "done"

        await SchedulerRunner(store=store, execute_fn=cancelled_meanwhile)._execute_task(task)

        assert ended == []


class TestTheSignals:
    def test_a_release_with_nothing_held_wakes_nobody(self):
        signals = SchedulerSignals()
        woken: list[int] = []
        signals.on_release(lambda: woken.append(1))

        signals.release()
        signals.hold("x")
        signals.release()
        signals.release()

        assert woken == [1]
        assert signals.held == ""

    def test_a_report_is_heard_only_when_it_changes(self):
        signals = SchedulerSignals()
        heard: list[int] = []
        signals.on_report(lambda: heard.append(1))

        signals.report(pending=True, waiting=2)
        signals.report(pending=True, waiting=2)
        signals.report(pending=True, waiting=3)
        signals.off_report(heard.clear)

        assert heard == [1, 1]

    def test_a_listener_that_raises_does_not_stop_the_others(self):
        signals = SchedulerSignals()
        heard: list[bool] = []

        def bad(_ok: bool) -> None:
            raise RuntimeError("listener")

        signals.on_ran(bad)
        signals.on_ran(heard.append)

        signals.ran(True)

        assert heard == [True]

    def test_a_listener_taken_off_hears_nothing(self):
        signals = SchedulerSignals()
        heard: list[object] = []
        signals.on_release(heard.append)  # type: ignore[arg-type]
        signals.on_ran(heard.append)
        signals.off_release(heard.append)  # type: ignore[arg-type]
        signals.off_ran(heard.append)

        signals.hold("x")
        signals.release()
        signals.ran(True)

        assert heard == []


async def _done() -> str:
    return "done"


async def _is(value: bool) -> bool:
    return value


async def _status_is(store: TaskStore, task_id: str, status: TaskStatus) -> bool:
    found = await store.get(task_id)
    return found is not None and found.status == status


async def _series_has(store: TaskStore, series_id: str, count: int) -> bool:
    tasks = await store.get_all(include_done=True)
    return len([t for t in tasks if t.series_id == series_id]) == count
