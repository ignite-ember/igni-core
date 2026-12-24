"""Scheduler surface — task execution + background runner lifecycle.

Extracted out of :mod:`igni_core.backend.server_loop`, which had
grown to own both the ``/loop`` continuation pump AND the scheduled-
task RPCs. Splitting the two:

* :class:`LoopController` (in ``server_loop.py``) — ``/loop`` pump.
* :class:`SchedulerController` (this file) — scheduler.

They compose via :attr:`LoopController.scheduler`; ``BackendServer``
delegates every scheduled-task RPC through ``self.loop.scheduler``.

Ownership of the :class:`SchedulerRunner` also moves here: the old
implementation smuggled the runner onto ``session.pool._scheduler_runner``
so a re-created ``LoopController`` could find the same instance. That
private-attr reach-in is gone — the runner now lives on
:attr:`SchedulerController._runner` and its explicit :meth:`stop`
gives shutdown paths a composable teardown seam.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

from igni_core.backend.schemas_scheduler import (
    TaskCompletedPayload,
    TaskCreatedPayload,
)
from igni_core.core.activity import background
from igni_core.core.config.group_policy.gate import RunGate
from igni_core.core.guardrails.person_message import PersonMessage
from igni_core.core.hooks.events import HookEvent
from igni_core.core.run_context import CURRENT_RUN_ID
from igni_core.core.scheduler.launcher import ScheduledRunLauncher
from igni_core.core.scheduler.models import ScheduledTask, TaskStatus
from igni_core.core.scheduler.person_zone import PersonTimeZone
from igni_core.core.scheduler.prompt import wrap_scheduled_prompt
from igni_core.core.scheduler.run_event import ScheduledRunEvent
from igni_core.core.scheduler.run_mode import TaskRunMode
from igni_core.core.scheduler.run_record import ScheduledRun
from igni_core.core.scheduler.run_store import RunLog
from igni_core.core.scheduler.runner import SchedulerRunner
from igni_core.core.scheduler.store import TaskStore
from igni_core.core.scheduler.task_spec import AUTO_REFUSAL, ScheduledTaskSpec
from igni_core.core.session.message_outcome import OutcomeKind, TurnOutcome
from igni_core.core.shell_secrets.use_report import SecretUseReporter
from igni_core.core.utils.response import extract_response_text
from igni_core.protocol import messages as msg
from igni_core.protocol.schemas.enums import SchedulerEventType

if TYPE_CHECKING:
    from igni_core.core.config.settings import Settings
    from igni_core.core.hooks.executor import HookExecutor
    from igni_core.core.session import Session

logger = logging.getLogger(__name__)


#: Runs one piece of agent work as the session's run (``RunController.run_unstreamed``).
AsRun = Callable[[Callable[[], Awaitable[str]]], Awaitable[str]]

TaskStartedCallback = Callable[[ScheduledRunEvent], None] | None
TaskCompletedCallback = Callable[[ScheduledRunEvent], None] | None


class SchedulerController:
    """Scheduled-task RPCs + background runner lifecycle for one :class:`Session`.

    Constructed once per :class:`LoopController` (which composes this
    controller on ``self.scheduler``) so ``BackendServer.loop.scheduler.*``
    is the single access path — no free-function facade.

    :meth:`start` is idempotent (returns the cached runner when
    already running); :meth:`stop` gives the composition root an
    explicit shutdown hook that composes with
    :meth:`BackendServer.shutdown`.
    """

    #: The poller running for each project directory in this process.
    _project_runners: ClassVar[dict[str, SchedulerRunner]] = {}

    #: Series a :meth:`run_now` is adding an occurrence to, in any session
    #: of this process: two presses at once must not start two runs.
    _being_added: ClassVar[set[str]] = set()

    def __init__(
        self,
        session: Session,
        settings: Settings | None,
        *,
        gate: RunGate,
        execute_fn: Callable[[str], Awaitable[str]] | None = None,
        as_run: AsRun | None = None,
    ) -> None:
        self._session = session
        # The run gate of the backend process: no scheduled task runs
        # while it is closed.
        self._gate = gate
        # How a task's work becomes the session's run: one at a time with
        # the person's turns, seen by ``get_processing``, stopped by
        # ``cancel_run``. Fixtures without a run controller run it bare.
        self._as_run: AsRun = as_run or (lambda work: work())
        # ``settings`` may be ``None`` in loop-pump-only test
        # fixtures that only care about the loop pump. Every
        # method that actually consults settings raises the natural
        # ``AttributeError`` in that state; the pump-only tests never
        # reach those methods.
        self._settings = settings
        # ``execute_fn`` is the runner's per-task callback. Default
        # binds to :meth:`execute` (the same async method exposed
        # via the RPC), so the scheduler dispatches through the
        # controller's own body and tests can inject a stub.
        self._execute_fn: Callable[[str], Awaitable[str]] = execute_fn or self.execute
        # Runner ownership lives here (previously smuggled onto
        # ``session.pool._scheduler_runner`` — that private-attr
        # reach-in is cured).
        self._runner: SchedulerRunner | None = None

    # ── Per-task RPCs ─────────────────────────────────────────────

    async def execute(self, description: str, run_id: str = "") -> str:
        """Run one scheduled task through the agent. Returns result text.

        The description is wrapped before it reaches the model. Passed raw it
        is indistinguishable from a message somebody just typed, so the agent
        could answer it by asking a clarifying question — and a scheduled run
        has nobody to answer. Wrapping here rather than in
        :class:`SchedulerRunner` covers both callers: the poller and the
        "run it now" RPC. Both are a stored task firing, not a live turn.
        """
        refusal = self._gate.reason
        if refusal:
            # Raised, not returned: a returned string would be recorded as
            # the task's successful result.
            raise RuntimeError(refusal)

        async def work() -> str:
            team = self._session.main_team
            token = CURRENT_RUN_ID.set(run_id)
            try:
                with PersonMessage.bound(description):
                    response = await team.arun(
                        wrap_scheduled_prompt(description), stream=False, run_id=run_id or None
                    )
            finally:
                CURRENT_RUN_ID.reset(token)
            outcome = TurnOutcome.from_run(response) if hasattr(response, "status") else None
            if outcome is not None and outcome.kind is OutcomeKind.PAUSED:
                # Raised, not returned: the pause text ("I have tools to
                # execute, but I need confirmation.") was recorded and
                # pushed as the task's successful result.
                tools = ", ".join(outcome.paused_tools) or "a tool call"
                raise RuntimeError(
                    f"the run stopped to ask for approval of {tools}, and a scheduled "
                    "task has nobody to approve it: add an allow rule for it"
                )
            return extract_response_text(response)

        return await self._as_run(work)

    async def cancel(self, task_id: str) -> msg.Info:
        """Mark a scheduled task as cancelled in the store.

        Refused for a task the store does not have, and for one that has
        already finished — its result stays as it was.
        """
        store = TaskStore(project_dir=self._session.project_dir)
        before = await store.cancel(task_id)
        if before is None:
            raise ValueError(f"no scheduled task {task_id!r}")
        if not before.is_active:
            raise ValueError(
                f"task {task_id} has already {before.value}; there is nothing to cancel"
            )
        return msg.Info(text=f"Cancelled task {task_id}")

    async def list_all(self, include_done: bool = True) -> list[ScheduledTask]:
        """Return every scheduled task from the store."""
        store = TaskStore(project_dir=self._session.project_dir)
        return await store.get_all(include_done=include_done)

    async def runs_of(self, task_id: str) -> list[ScheduledRun]:
        """Every run of the task — any occurrence's id names its series — newest first."""
        task = await TaskStore(project_dir=self._session.project_dir).get(task_id)
        series = task.series_id if task is not None else task_id
        return await RunLog(project_dir=self._session.project_dir).for_task(series)

    async def set_mode(self, task_id: str, mode: TaskRunMode) -> ScheduledTask:
        """Give the task's series ``mode`` from its next run on: the person's call alone."""
        task = await TaskStore(project_dir=self._session.project_dir).set_mode(task_id, mode)
        if task is None:
            raise ValueError(f"no scheduled task {task_id!r}")
        return task

    async def create(self, spec: ScheduledTaskSpec) -> ScheduledTask:
        """Schedule the task ``spec`` asks for; ``ValueError`` saying why it cannot be."""
        task = spec.to_task(PersonTimeZone.shared().current())
        await TaskStore(project_dir=self._session.project_dir).add(task)
        await self.report_secret_uses()
        return task

    async def run_now(self, task_id: str) -> ScheduledTask:
        """Add an occurrence of the task due now; the runner runs it as it runs any other."""
        refusal = self._gate.reason
        if refusal:
            raise ValueError(refusal)
        store = TaskStore(project_dir=self._session.project_dir)
        task = await store.get(task_id)
        if task is None:
            raise ValueError(f"no scheduled task {task_id!r}")
        busy = f"a run of task {task_id} is already due or running"
        if task.series_id in self._being_added:
            raise ValueError(busy)
        self._being_added.add(task.series_id)
        try:
            now = datetime.now(UTC)
            if any(
                t.series_id == task.series_id and (t.status is TaskStatus.running or t.due <= now)
                for t in await store.get_all()
            ):
                raise ValueError(busy)
            run = task.once_more(now)
            await store.add(run)
        finally:
            self._being_added.discard(task.series_id)
        await self.report_secret_uses()
        return run

    async def update(
        self, task_id: str, spec: ScheduledTaskSpec, mode: TaskRunMode | None
    ) -> ScheduledTask:
        """Make a pending task what ``spec`` asks for; its id, series and mode (unless given) stay."""
        if mode is TaskRunMode.AUTO:
            raise ValueError(AUTO_REFUSAL)
        store = TaskStore(project_dir=self._session.project_dir)
        old = await store.get(task_id)
        if old is None:
            raise ValueError(f"no scheduled task {task_id!r}")
        fresh = spec.model_copy(update={"permission_mode": TaskRunMode.ASK}).to_task(
            PersonTimeZone.shared().current()
        )
        task = fresh.model_copy(
            update={
                "id": old.id,
                "series_id": old.series_id,
                "created_at": old.created_at,
                "attempt": old.attempt,
                "retry_of": old.retry_of,
                "permission_mode": mode or old.permission_mode,
            }
        )
        if not await store.replace_pending(task):
            raise ValueError(
                f"task {task_id} is {old.status.value}; only a pending task can be changed"
            )
        await self.report_secret_uses()
        return task

    async def delete(self, task_id: str) -> int:
        """Delete the task's series; a run going now is cancelled. How many were deleted."""
        removed = await TaskStore(project_dir=self._session.project_dir).remove_series(task_id)
        if (
            removed == 0
            and await TaskStore(project_dir=self._session.project_dir).get(task_id) is None
        ):
            raise ValueError(f"no scheduled task {task_id!r}")
        await self.report_secret_uses()
        return removed

    async def report_secret_uses(self) -> None:
        """Tell igni server the pending tasks that name secrets, by name: one per series."""
        tasks = await TaskStore(project_dir=self._session.project_dir).get_all()
        SecretUseReporter.shared().scheduled_tasks(
            [(task.description.strip().splitlines()[0], task.secrets) for task in tasks]
        )

    # ── Runner lifecycle ─────────────────────────────────────────

    def start(
        self,
        on_task_started: TaskStartedCallback = None,
        on_task_completed: TaskCompletedCallback = None,
        launcher: ScheduledRunLauncher | None = None,
    ) -> SchedulerRunner:
        """Start the background scheduler poller. Idempotent —
        returns the cached runner when one is already running.

        ``launcher`` starts each run in a session of its own; without one
        (a backend with no pool) a run is :meth:`execute` in this session.
        """
        if self._runner is not None and self._runner.is_running:
            return self._runner
        # One poller per project in this process. Every session of a
        # backend has its own controller over the same task store: a
        # window's ``scheduler.start()`` beside the boot runner made two
        # pollers, each ran every due task and scheduled its next
        # occurrence, and a recurring task doubled every period.
        key = self._project_key()
        running = self._project_runners.get(key)
        if running is not None and running.is_running:
            return running

        assert self._settings is not None, (
            "SchedulerController.start requires Settings; the pump-only "
            "test fixture that omits Settings should never reach this method"
        )
        sched_cfg = self._settings.scheduler
        store = TaskStore(project_dir=self._session.project_dir)

        session = self._session
        # Read per fire, as the run's hook gate does: a plugin reload,
        # ``/hooks reload`` or a trust change gives the session a new
        # executor, and New chat a new id, while the runner lives on.
        bridge = self._TaskHookBridge(
            session_id=lambda: session.session_id,
            hook_executor=lambda: session.hook_executor,
            user_on_started=on_task_started,
            user_on_completed=on_task_completed,
        )

        runner = SchedulerRunner(
            store=store,
            execute_fn=self._execute_fn,
            launcher=launcher,
            on_task_started=bridge.on_started,
            on_task_completed=bridge.on_completed,
            poll_interval=sched_cfg.poll_interval,
            task_timeout=sched_cfg.task_timeout,
            max_concurrent=sched_cfg.max_concurrent,
        )
        runner.start()
        self._runner = runner
        self._project_runners[key] = runner
        # The tasks as stored, so a VM back from a restart reports them before any change.
        background.start(
            self.report_secret_uses(),
            holder="secret-uses",
            reason="reading the tasks that name secrets",
        )
        return runner

    def _project_key(self) -> str:
        return str(Path(self._session.project_dir).resolve())

    async def stop(self) -> None:
        """Stop the background runner. No-op when never started.

        Gives :class:`BackendServer` shutdown paths a composable
        teardown seam — the previous implementation left the runner
        pinned to the session pool with no explicit stop call site.
        """
        runner = self._runner
        if runner is None:
            return
        try:
            await runner.aclose()
        finally:
            self._runner = None
            key = self._project_key()
            if self._project_runners.get(key) is runner:
                del self._project_runners[key]

    @property
    def runner(self) -> SchedulerRunner | None:
        """Currently-running :class:`SchedulerRunner` or ``None``.

        Read-only accessor for tests that want to assert on runner
        state without going through :meth:`start`.
        """
        return self._runner

    # ── Nested hook bridge ───────────────────────────────────────

    class _TaskHookBridge:
        """Adapts the runner's ``(task_id, description[, success])``
        callback shape onto :class:`HookExecutor` events.

        Was two 20-line closures inside ``start_scheduler``; making
        the bridge a first-class object with two ``on_*`` methods
        replaces the ad-hoc pub/sub adapter and gives every fire
        site a typed :class:`TaskCreatedPayload` /
        :class:`TaskCompletedPayload` instead of a hand-built dict.
        """

        def __init__(
            self,
            *,
            session_id: Callable[[], str],
            hook_executor: Callable[[], HookExecutor],
            user_on_started: TaskStartedCallback,
            user_on_completed: TaskCompletedCallback,
        ) -> None:
            self._session_id_of = session_id
            self._hook_executor_of = hook_executor
            self._user_on_started = user_on_started
            self._user_on_completed = user_on_completed

        def on_started(self, event: ScheduledRunEvent) -> None:
            """Runner callback for a run starting. Fires the user callback
            (if any) then dispatches the typed ``TaskCreated`` hook."""
            if self._user_on_started is not None:
                self._user_on_started(event)
            payload = TaskCreatedPayload(
                session_id=self._session_id_of(),
                task_id=event.task_id,
                description=event.description,
                run_session_id=event.session_id,
            )
            background.start(
                self._hook_executor_of().execute(
                    event=HookEvent.TASK_CREATED.value,
                    payload=payload,
                ),
                holder="hook",
                reason=HookEvent.TASK_CREATED.value,
            )

        def on_completed(self, event: ScheduledRunEvent) -> None:
            """Runner callback for a run being over. Fires the user
            callback (if any) then dispatches the typed
            ``TaskCompleted`` hook with a two-value status enum."""
            if self._user_on_completed is not None:
                self._user_on_completed(event)
            # ``status`` wire values match :class:`SchedulerEventType`
            # members — ``COMPLETED`` on success, ``ERROR`` (the
            # legacy alias for ``FAILED``) on failure, which the
            # hook-payload literal FE consumers key on keeps.
            payload = TaskCompletedPayload(
                session_id=self._session_id_of(),
                task_id=event.task_id,
                description=event.description,
                status=(
                    SchedulerEventType.COMPLETED.value
                    if event.succeeded
                    else SchedulerEventType.ERROR.value
                ),
                run_session_id=event.session_id,
            )
            background.start(
                self._hook_executor_of().execute(
                    event=HookEvent.TASK_COMPLETED.value,
                    payload=payload,
                ),
                holder="hook",
                reason=HookEvent.TASK_COMPLETED.value,
            )


__all__ = [
    "AsRun",
    "SchedulerController",
    "TaskStartedCallback",
    "TaskCompletedCallback",
]
