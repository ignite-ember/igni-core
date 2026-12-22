"""A run with no session of its own: the task's work handed to a function, its answer the result."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from igni_core.core.scheduler.launcher import ScheduledRunLauncher
from igni_core.core.scheduler.models import ScheduledTask
from igni_core.core.scheduler.run_handle import ScheduledRunHandle
from igni_core.core.scheduler.run_outcome import RunOutcome
from igni_core.core.scheduler.run_record import ScheduledRun


class BareRunLauncher(ScheduledRunLauncher):
    """Runs a task's description through ``execute_fn``; used where no session pool exists."""

    def __init__(self, execute_fn: Callable[[str], Awaitable[str]]) -> None:
        self._execute_fn = execute_fn

    async def launch(self, task: ScheduledTask) -> ScheduledRunHandle:
        return _BareRun(task, self._execute_fn)


class _BareRun(ScheduledRunHandle):
    def __init__(self, task: ScheduledTask, execute_fn: Callable[[str], Awaitable[str]]) -> None:
        self._task = task
        self._execute_fn = execute_fn
        self._run = ScheduledRun.fire(
            task_id=task.series_id,
            occurrence_id=task.id,
            session_id="",
            title="",
            mode=task.permission_mode,
            attempt=task.attempt,
            retry_of=task.retry_of,
        )

    @property
    def run(self) -> ScheduledRun:
        return self._run

    async def first_stop(self) -> ScheduledRun:
        if self._task.workflow:
            self._run = self._run.ended(
                RunOutcome.FAILED,
                "A task that starts a workflow runs in a session of igni's backend, "
                "and this scheduler has none.",
            )
            return self._run
        try:
            result = await self._execute_fn(self._task.description)
        except Exception as exc:
            self._run = self._run.ended(RunOutcome.FAILED, str(exc))
        else:
            self._run = self._run.ended(RunOutcome.SUCCEEDED, str(result))
        return self._run

    async def settled(self) -> ScheduledRun:
        return self._run

    async def abort(self, reason: str) -> ScheduledRun:
        self._run = self._run.ended(RunOutcome.FAILED, reason)
        return self._run
