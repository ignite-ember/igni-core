"""Background scheduler runner — polls for due tasks and runs them.

Each due task's run is started by a :class:`ScheduledRunLauncher`: in the
backend, a session of its own. Starting runs is bounded by an asyncio
semaphore (one at a time by default), and a run's working part has a
timeout. A run that pauses on an approval stops counting against both: it
waits in its session, and its task is settled when it is answered or gives up.
"""

import asyncio
import contextlib
import logging
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime
from typing import Any

from igni_core.core.activity import ActivityRegistry, BusyKind, background
from igni_core.core.scheduler.bare_launcher import BareRunLauncher
from igni_core.core.scheduler.launcher import ScheduledRunLauncher
from igni_core.core.scheduler.models import ScheduledTask, TaskStatus
from igni_core.core.scheduler.run_event import ScheduledRunEvent
from igni_core.core.scheduler.run_handle import ScheduledRunHandle
from igni_core.core.scheduler.run_outcome import RunOutcome
from igni_core.core.scheduler.run_record import ScheduledRun
from igni_core.core.scheduler.signals import SchedulerSignals
from igni_core.core.scheduler.store import TaskStore

logger = logging.getLogger(__name__)

RunListener = Callable[[ScheduledRunEvent], Any]


class SchedulerRunner:
    """Polls the task store and executes due tasks with bounded concurrency.

    Parameters
    ----------
    store:
        The task store to poll.
    execute_fn:
        Async callback ``(task_description: str) -> str`` that runs the task
        and returns the result text — the launcher used when ``launcher`` is
        not given (no session of its own).
    on_task_started:
        Optional callback when a task's run starts, with its
        :class:`ScheduledRunEvent` (the run's session among it).
    on_task_completed:
        Optional callback when a task's run is over (success or failure), with
        its :class:`ScheduledRunEvent`: ``detail`` is the result text on success
        and the reason on failure.
    poll_interval:
        Seconds between polls. Default 30.
    task_timeout:
        Maximum seconds a single task may run before being cancelled.
        Default 300 (5 minutes).
    max_concurrent:
        Maximum number of runs working at the same time. Default 1
        (sequential execution).
    launcher:
        Starts each run; :class:`BareRunLauncher` over ``execute_fn`` when absent.
    """

    def __init__(
        self,
        store: TaskStore,
        execute_fn: Callable[[str], Coroutine[Any, Any, str]] | None = None,
        on_task_started: RunListener | None = None,
        on_task_completed: RunListener | None = None,
        poll_interval: float = 30,
        task_timeout: float = 300,
        max_concurrent: int = 1,
        *,
        launcher: ScheduledRunLauncher | None = None,
    ):
        if launcher is None:
            if execute_fn is None:
                raise ValueError("SchedulerRunner needs a launcher or an execute_fn")
            launcher = BareRunLauncher(execute_fn)
        self._store = store
        self._launcher = launcher
        self._on_task_started = on_task_started
        self._on_task_completed = on_task_completed
        self._poll_interval = poll_interval
        self._task_timeout = task_timeout
        self._semaphore = asyncio.Semaphore(max(1, max_concurrent))
        self._running = False
        self._poll_task: asyncio.Task | None = None
        #: Set while the poll loop sleeps between checks — the only point
        #: where cancelling it interrupts nothing.
        self._poll_idle = False
        self._poked: asyncio.Event | None = None
        self._active_tasks: set[asyncio.Task] = set()
        #: The tasks the runs work in — not the tasks that follow a paused
        #: run, which wait for the person and are given up at the shutdown.
        self._run_tasks: set[asyncio.Task] = set()
        #: The runs that are working now, so a shutdown can ask them to stop.
        self._active_handles: set[ScheduledRunHandle] = set()
        self._wake_holder = f"scheduler:{id(self):x}"
        self._next_due: datetime | None = None

    def start(self) -> None:
        """Start the background polling loop."""
        if self._running:
            return
        self._running = True
        self._poll_task = background.daemon(self._poll_loop(), name="scheduler-poll")
        logger.info(
            "Scheduler started (poll every %.0fs, timeout %.0fs, max concurrent %d)",
            self._poll_interval,
            self._task_timeout,
            self._semaphore._value,
        )

    def stop(self) -> asyncio.Task | None:
        """Stop the polling loop and cancel active task executions.

        A loop asleep between checks is cancelled. One in the middle of a
        check is not: it is told to stop and finishes the check first.
        Returns the poll task, for :meth:`aclose`.

        The runs are cancelled where they stand. :meth:`aclose` asks them
        to stop instead, which is what a shutdown wants.
        """
        task = self._stop_polling()
        self._cancel_active_tasks()
        return task

    def _stop_polling(self) -> asyncio.Task | None:
        """Stop the polling loop; the runs are stopped apart from it."""
        self._running = False
        task, self._poll_task = self._poll_task, None
        if task is not None:
            if self._poll_idle:
                task.cancel()
            elif self._poked is not None:
                self._poked.set()
        ActivityRegistry.shared().wake(self._wake_holder, None)
        logger.info("Scheduler stopped")
        return task

    def _cancel_active_tasks(self) -> None:
        """Cancel the task executions that are still working."""
        for t in self._active_tasks:
            t.cancel()
        self._active_tasks.clear()

    #: How long :meth:`aclose` waits in all: for the runs to stop, for the
    #: check in flight to finish, and for the runs to be written down.
    CLOSE_TIMEOUT_SECONDS = 10.0

    async def aclose(self) -> None:
        """Stop the scheduler: the runs stop first, then the poll loop ends.

        The runs are asked to stop and are given time to do it. A run that
        does not stop in time is cancelled all the same — but a
        cancellation inside a database call leaves SQLAlchemy's shielded
        close of the aiosqlite connection waiting on a worker that will
        never answer, and the event loop then cannot close — the
        backend's shutdown hung there. Asking first is what keeps a
        shutdown from hanging there.

        A run that waits on the person is not asked to stop: it waits in
        its session, and the person answers it — now, or after the next
        start. Nor is one whose work goes on after the next start.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.CLOSE_TIMEOUT_SECONDS
        task = self._stop_polling()
        await self._stop_active_runs(deadline)
        if task is not None and not task.done():
            _done, pending = await asyncio.wait({task}, timeout=max(0.0, deadline - loop.time()))
            if pending:
                logger.warning("Scheduler check did not finish in time; cancelling it")
                task.cancel()
        await self._wait_for_the_runs(deadline)
        self._cancel_active_tasks()

    async def _stop_active_runs(self, deadline: float) -> None:
        """Ask the runs that are working to stop, and wait for them to say they have.

        A run that waits on the person is left as it is: it holds an
        approval in its session, and the person is the one who answers
        it. Asking it to stop would take the approval away with it.
        """
        handles = [
            h
            for h in list(self._active_handles)
            if h.run.outcome is not RunOutcome.WAITING and not h.run.outcome.is_final
        ]
        if not handles:
            return
        await asyncio.gather(*(self._stop_one_run(h, deadline) for h in handles))

    async def _wait_for_the_runs(self, deadline: float) -> None:
        """Give the runs that were asked to stop the time to be recorded as they end.

        A run that stops is written down: its task stands at what happened
        to it, and a recurring task gets its next occurrence. Cancelling
        the run instead would leave the task standing at "running" for
        ever, and its schedule would never come round again.
        """
        running = [t for t in self._run_tasks if not t.done()]
        if not running:
            return
        loop = asyncio.get_running_loop()
        _done, pending = await asyncio.wait(running, timeout=max(0.0, deadline - loop.time()))
        if pending:
            logger.warning("A scheduled run did not end in time")

    async def _stop_one_run(self, handle: ScheduledRunHandle, deadline: float) -> None:
        """Ask one run to stop, and give up on it when it will not."""
        loop = asyncio.get_running_loop()
        left = deadline - loop.time()
        if left <= 0:
            logger.warning("A scheduled run did not stop in time")
            return
        try:
            async with asyncio.timeout(left):
                if not await handle.set_aside():
                    await handle.abort("the scheduler stopped")
        except TimeoutError:
            logger.warning("A scheduled run did not stop in time")
        except Exception:
            logger.exception("A scheduled run could not be stopped")

    @property
    def is_running(self) -> bool:
        return self._running

    async def _poll_loop(self) -> None:
        poked = self._poked = asyncio.Event()
        loop = asyncio.get_running_loop()

        def poke() -> None:
            loop.call_soon_threadsafe(poked.set)

        registry = ActivityRegistry.shared()
        registry.on_rearm(poke)
        signals = SchedulerSignals.shared()
        # Runs the host held (a VM waiting for its person's sign-in) run on release.
        signals.on_release(poke)
        try:
            await self._adopt_unsettled()
            while self._running:
                try:
                    await self._check_and_spawn()
                except Exception:
                    logger.exception("Scheduler poll error")
                if not self._running:
                    break
                self._poll_idle = True
                try:
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(poked.wait(), self._next_delay())
                finally:
                    self._poll_idle = False
                poked.clear()
        finally:
            registry.off_rearm(poke)
            signals.off_release(poke)

    #: How long the loop sleeps with nothing pending, unless poked: a task
    #: added in this process pokes it (``TaskStore.add``), and so does a
    #: restore (``ActivityRegistry.rearm``). Waking every ``poll_interval``
    #: with nothing to do would only dirty an idle process's memory.
    IDLE_POLL_SECONDS = 300.0

    def _next_delay(self) -> float:
        """Until the next task is due by the wall clock, at most ``poll_interval``."""
        if self._next_due is None:
            return max(self._poll_interval, self.IDLE_POLL_SECONDS)
        until = (self._next_due - datetime.now(UTC)).total_seconds()
        return min(self._poll_interval, max(0.0, until))

    async def _check_and_spawn(self) -> None:
        """Find due tasks and spawn them, respecting the concurrency limit."""
        due_tasks = await self._store.get_due_tasks()
        signals = SchedulerSignals.shared()
        if signals.held:
            # Left pending, not failed, and no wake for them: the release
            # wakes this loop, and they run then.
            pending = await self._publish_wake(held=True)
            signals.report(pending=pending, waiting=len(due_tasks))
            logger.info("Holding %d due scheduled task(s): %s", len(due_tasks), signals.held)
            return
        pending = await self._publish_wake()
        signals.report(pending=pending or bool(due_tasks), waiting=0)
        for task in due_tasks:
            # Mark as running so the next poll doesn't pick it up again
            await self._store.update_status(task.id, TaskStatus.running)
            logger.info("Spawning scheduled task %s: %s", task.id, task.description)

            bg = background.start(
                self._run_with_semaphore(task),
                holder=f"scheduled-task:{task.id}",
                reason=task.description[:80],
                kind=BusyKind.SCHEDULED_TASK,
            )
            self._track_run(bg)

    def _track(self, task: asyncio.Future[Any]) -> None:
        self._active_tasks.add(task)  # type: ignore[arg-type]
        task.add_done_callback(self._active_tasks.discard)  # type: ignore[arg-type]

    def _track_run(self, task: asyncio.Future[Any]) -> None:
        """Track the task a run works in: it is active, and it has to end."""
        self._track(task)
        self._run_tasks.add(task)  # type: ignore[arg-type]
        task.add_done_callback(self._run_tasks.discard)  # type: ignore[arg-type]

    async def _publish_wake(self, *, held: bool = False) -> bool:
        """Tell the activity registry when the next task is due; answer whether one is pending.

        So a process that is suspended while nothing runs is woken for
        it (``core/activity``). The store answers in UTC; a naive time is
        read as the machine's local time. While runs are ``held`` there is
        no wake: what is due waits for the release, not for the clock.
        """
        try:
            due = await self._store.next_pending_at()
        except Exception:
            logger.debug("could not read the next scheduled task", exc_info=True)
            return False
        at = due.astimezone(UTC) if due is not None and not held else None
        self._next_due = at
        ActivityRegistry.shared().wake(self._wake_holder, at, "a scheduled task")
        return due is not None

    async def _run_with_semaphore(self, task: ScheduledTask) -> None:
        """Acquire the semaphore, then run the task."""
        async with self._semaphore:
            await self._execute_task(task)

    async def _execute_task(self, task: ScheduledTask) -> None:
        """Start the task's run and wait until it ends or pauses, with a timeout.

        A recurring task gets its next occurrence once the run is over, or
        as soon as it pauses on the person: the schedule does not wait on
        an approval.
        """
        try:
            handle = await self._launcher.launch(task)
        except Exception as exc:
            logger.error("Task %s could not start: %s", task.id, exc)
            failed = ScheduledRun.fire(
                task_id=task.series_id,
                occurrence_id=task.id,
                session_id="",
                title="",
                mode=task.permission_mode,
                attempt=task.attempt,
                retry_of=task.retry_of,
            ).ended(RunOutcome.FAILED, str(exc))
            await self._finish(task, failed, reschedule=True)
            return

        self._notify(
            self._on_task_started,
            ScheduledRunEvent.of(handle.run, task_id=task.id, description=task.description),
            "on_task_started",
            task.id,
        )

        self._active_handles.add(handle)
        try:
            try:
                run = await asyncio.wait_for(handle.first_stop(), timeout=self._task_timeout)
            except TimeoutError:
                logger.error("Task %s timed out after %.0fs", task.id, self._task_timeout)
                run = await handle.abort(f"Task timed out after {self._task_timeout:.0f}s")
            except Exception as exc:
                logger.error("Task %s failed: %s", task.id, exc)
                run = await handle.abort(str(exc))

            if run.outcome is RunOutcome.WAITING:
                logger.info("Task %s waits on the person in session %s", task.id, run.session_id)
                await self._reschedule_if_recurring(task.id)
                self._track(
                    background.daemon(self._settle_later(task, handle), name="scheduled-run-wait")
                )
                return
            if not run.outcome.is_final:
                logger.info("Task %s goes on when igni starts again", task.id)
                return
            await self._finish(task, run, reschedule=True)
        finally:
            self._active_handles.discard(handle)

    async def _settle_later(self, task: ScheduledTask, handle: ScheduledRunHandle) -> None:
        """Wait for a paused run to be answered or to give up, then settle its task."""
        try:
            run = await handle.settled()
        except Exception as exc:
            logger.error("Task %s: its paused run could not be followed: %s", task.id, exc)
            run = await handle.abort(str(exc))
        await self._finish(task, run, reschedule=False)

    async def _adopt_unsettled(self) -> None:
        """Pick up the runs a previous process left: settle the dead, follow the waiting."""
        try:
            handles = await self._launcher.adopt_unsettled()
        except Exception:
            logger.exception("could not pick up the scheduled runs left unfinished")
            return
        for handle in handles:
            task = await self._store.get(handle.run.occurrence_id)
            if task is None:
                continue
            if handle.run.outcome.is_final:
                await self._finish(task, handle.run, reschedule=True)
            else:
                if not await self._has_next(task):
                    # igni stopped before this occurrence came to a stop, where the next is made.
                    await self._reschedule_if_recurring(task.id)
                self._track(
                    background.daemon(self._settle_later(task, handle), name="scheduled-run-wait")
                )

    async def _has_next(self, task: ScheduledTask) -> bool:
        """Whether the series has an occurrence after ``task``, whatever became of it."""
        return any(
            other.series_id == task.series_id and other.scheduled_at > task.scheduled_at
            for other in await self._store.get_all(include_done=True)
        )

    async def _finish(self, task: ScheduledTask, run: ScheduledRun, *, reschedule: bool) -> None:
        """Write the task's outcome, tell the listener, say how the run ended, and schedule on."""
        succeeded = run.outcome is RunOutcome.SUCCEEDED
        # ``unless_cancelled``: a cancel issued while the task was running
        # used to be overwritten here, so the user was told the recurring
        # schedule had stopped and the next occurrence was created anyway.
        if succeeded:
            written = await self._store.update_status(
                task.id, TaskStatus.completed, result=run.detail, unless_cancelled=True
            )
            logger.info("Task %s completed", task.id)
        else:
            written = await self._store.update_status(
                task.id, TaskStatus.failed, error=run.detail, unless_cancelled=True
            )
            logger.error("Task %s failed: %s", task.id, run.detail)

        if written is False:
            # The terminal write lost to a cancel. Neither notifying a
            # completion nor rescheduling is honest here — the user was
            # told the schedule had stopped.
            logger.info("Task %s was cancelled while running — not rescheduling", task.id)
            return

        self._notify(
            self._on_task_completed,
            ScheduledRunEvent.of(run, task_id=task.id, description=task.description),
            "on_task_completed",
            task.id,
        )
        # How the run ended, for the host that waited for it.
        SchedulerSignals.shared().ran(succeeded)
        if run.outcome is RunOutcome.FAILED:
            await self._retry(task, run)
        if reschedule:
            # Even after failure — the schedule continues.
            await self._reschedule_if_recurring(task.id)

    async def _retry(self, task: ScheduledTask, run: ScheduledRun) -> None:
        """Try a failed run again as one more occurrence, while the task has retries left.

        A run that gave up on its approval is not tried again: nobody
        answered, and asking again would not change that.
        """
        again = task.retry(run.run_id, datetime.now(UTC))
        if again is None:
            return
        await self._store.add(again)
        logger.info(
            "Task %s failed; trying it again as %s (try %d of %d)",
            task.id,
            again.id,
            again.attempt,
            task.retries,
        )

    @staticmethod
    def _notify(
        listener: RunListener | None, event: ScheduledRunEvent, name: str, task_id: str
    ) -> None:
        """A callback is a courtesy to a listener: one that raises changes nothing."""
        if listener is None:
            return
        try:
            listener(event)
        except Exception:
            logger.exception("%s callback failed for task %s", name, task_id)

    async def _reschedule_if_recurring(self, task_id: str) -> None:
        """If the task has a recurrence pattern, create the next occurrence."""
        task = await self._store.get(task_id)
        if not task or not task.recurrence:
            return
        if task.status == TaskStatus.cancelled:
            logger.info("Task %s cancelled — recurrence stopped", task_id)
            return
        # ``now`` collapses the occurrences that elapsed while igni was
        # closed: one catch-up run, then back on phase, in the task's zone.
        next_task = task.next_occurrence(datetime.now(UTC))
        if next_task is None:
            logger.warning("Could not compute next occurrence for task %s", task_id)
            return
        await self._store.add(next_task)
        logger.info(
            "Rescheduled recurring task %s → %s at %s (%s)",
            task_id,
            next_task.id,
            next_task.scheduled_at.strftime("%Y-%m-%d %H:%M"),
            next_task.time_zone,
        )
