"""One workflow run: its events in, its records out, its phase.

:class:`WorkflowEventSink` is the single place a ``workflow_event`` is
numbered, kept, persisted and pushed. :class:`WorkflowRun` drains the runtime's stdout,
answers ``agent()`` calls, and makes sure every run ends on a terminal
record, synthesising one when the process exits without saying.

A durable run (``meta.durable``) has a :class:`WorkflowCheckpoint` too: its
steps are kept as they go, closing igni leaves it where it is for the next
igni to continue, and what it cannot go on from by itself ends the process,
not the run (``workflow_needs_attention``).

While all its script is blocked on is waits (``ask()``, ``waitFor()``), the run
needs no process: after :data:`PARK_AFTER_SECONDS` it is put away, its process
and with it its busy lease gone, and continued once a wait is settled.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Iterable
from typing import TYPE_CHECKING

from igni_core.backend.schemas_workflow_events import (
    AgentRequestEvent,
    AgentResponseMessage,
    ParkableEvent,
    TimerRequestEvent,
    ToolRequestEvent,
    WaitRequestEvent,
    WaitRequestPayload,
    WorkflowAttentionPayload,
    WorkflowCompletedEvent,
    WorkflowEventRecord,
    WorkflowFailedEvent,
    WorkflowHaltedEvent,
    WorkflowRuntimeEvent,
    WorkflowUncertainStep,
    WorkflowWaitingPayload,
    WorkflowWaitOpenedPayload,
)
from igni_core.backend.schemas_workflow_runs import LOG_LINES_KEPT
from igni_core.backend.schemas_workflow_waits import WaitReply
from igni_core.backend.schemas_workflows import (
    WorkflowCancelOutcome,
    WorkflowRunIdentity,
    WorkflowRunPhase,
)
from igni_core.backend.workflow_agent_bridge import WorkflowAgentBridge
from igni_core.backend.workflow_checkpoint import WorkflowCheckpoint
from igni_core.backend.workflow_hitl import WorkflowApprovalRelay
from igni_core.backend.workflow_runtime_process import WorkflowRuntimeProcess
from igni_core.backend.workflow_tool_bridge import WorkflowToolBridge
from igni_core.core.activity import ActivityRegistry, background
from igni_core.core.config.group_policy.gate import RunGate
from igni_core.core.session.event_log_schema import WorkflowEventDraft
from igni_core.core.workflows.records import DurableRunState, StepStart
from igni_core.core.workflows.store import StaleClaimError, WorkflowSaveError
from igni_core.core.workflows.waits import WaitRecord

if TYPE_CHECKING:
    from igni_core.backend.push_bridge import PushNotificationBridge
    from igni_core.core.sandbox_approvals.schemas import RunApprovals
    from igni_core.core.session.core import Session

logger = logging.getLogger(__name__)

#: How long :meth:`WorkflowRun.finish` waits for the drain to read the
#: last lines once the process has exited.
DRAIN_FLUSH_SECONDS = 2.0

#: How long a run that only waits keeps its process, in case what it waits for comes at once.
PARK_AFTER_SECONDS = 30.0


class WorkflowEventSink:
    """Numbers each record of one run, keeps it, appends it to the session log,
    then pushes it to every window, addressed to the run's session.

    ``run_seq`` is given here, in publish order, so the copy kept, the one
    logged and the one pushed carry the same number.
    """

    def __init__(
        self,
        session: Session,
        push: PushNotificationBridge,
        *,
        earlier: Iterable[WorkflowEventRecord] = (),
    ) -> None:
        """``earlier`` are the records a continued run has already."""
        self._session = session
        self._push = push
        # Read once: the run belongs to the chat it was started in, even
        # after the window's backend moves to another.
        self._session_id = session.session_id
        self._records: list[WorkflowEventRecord] = list(earlier)
        self._continued = bool(self._records)
        self._keys = {record.event_key for record in self._records if record.event_key}
        self._log_lines = sum(record.type == "log" for record in self._records)

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def records(self) -> list[WorkflowEventRecord]:
        """Every record published so far, oldest first."""
        return list(self._records)

    async def publish(self, record: WorkflowEventRecord) -> None:
        if record.event_key in self._keys:
            # A replay tells again what it did the first time.
            return
        if record.event_key:
            self._keys.add(record.event_key)
        if record.type == "log" and self._log_lines >= LOG_LINES_KEPT:
            if self._continued:
                # Not kept the first time either, so nothing says whether it was shown.
                return
            # Past the cap a line still reaches the windows watching, unnumbered
            # and unkept, so what is kept stays bounded and without a gap.
            self._push.workflow_event(record, session_id=self._session_id)
            return
        if record.type == "log":
            self._log_lines += 1
        last = self._records[-1].run_seq if self._records else 0
        record = record.model_copy(update={"run_seq": last + 1})
        self._records.append(record)
        result = await self._session.append_event(WorkflowEventDraft(payload=record))
        if result.error:
            # A failed persist must not stop the push — the windows
            # are watching live. The log gap is reported, not raised.
            logger.warning(
                "workflow event %s not persisted: %s", record.workflow_run_id, result.error
            )
        self._push.workflow_event(record, session_id=self._session_id)


class WorkflowRun:
    """A live run, from spawn to its terminal record.

    ``phase`` has one writer, :meth:`_transition_to`, and never leaves a
    terminal value: a cancel that races a completion keeps the completion.
    """

    def __init__(
        self,
        *,
        identity: WorkflowRunIdentity,
        process: WorkflowRuntimeProcess,
        sink: WorkflowEventSink,
        bridge: WorkflowAgentBridge,
        tools: WorkflowToolBridge | None = None,
        checkpoint: WorkflowCheckpoint | None = None,
    ) -> None:
        self._identity = identity
        self._process = process
        self._sink = sink
        self._bridge = bridge
        self._tools = tools
        self._phase = WorkflowRunPhase.RUNNING
        self._drain_task: asyncio.Future[None] | None = None
        self._started_at = int(time.time() * 1000)
        #: What a durable run keeps; ``None`` for any other.
        self._checkpoint = checkpoint
        #: The calls being answered, for a durable run to stop with its process.
        self._answers: set[asyncio.Future[None]] = set()
        #: Why a durable run was stopped until a person decides; empty while it was not.
        self._attention = ""
        self._failed_step = ""
        self._closing = False
        #: Another igni has the run, or it could not be let go: say nothing more about it.
        self._lost = False
        #: The waits the script is blocked on, by key.
        self._waiting: dict[str, WaitRequestPayload] = {}
        #: Whether waits are all it is blocked on, and since which change of that.
        self._parkable = False
        self._idle_round = 0
        self._park_timer: asyncio.Future[None] | None = None
        self._parked = False
        # Opening a wait, telling the script what one came to, and putting the run
        # away or stopping it happen one at a time.
        self._waits_lock = asyncio.Lock()

    @classmethod
    def for_session(
        cls,
        *,
        identity: WorkflowRunIdentity,
        process: WorkflowRuntimeProcess,
        session: Session,
        push: PushNotificationBridge,
        gate: RunGate,
        approvals: RunApprovals | None = None,
        secrets: list[str] | None = None,
        checkpoint: WorkflowCheckpoint | None = None,
        sink: WorkflowEventSink | None = None,
    ) -> WorkflowRun:
        """A run whose records go to ``session`` and ``push``, and whose
        ``agent()`` calls are answered by ``session``'s team.

        ``gate`` is the run gate of the backend process: while it is
        closed, every ``agent()`` call is refused. ``approvals`` is the run's
        own approvals policy, already held to its VM's. ``secrets`` are the
        only secrets its calls' shell commands get; ``None`` for all.
        ``checkpoint`` makes it durable; ``sink`` is a continued run's, which
        has published already."""
        relay = WorkflowApprovalRelay(session, push)
        return cls(
            identity=identity,
            process=process,
            sink=sink or WorkflowEventSink(session, push),
            checkpoint=checkpoint,
            bridge=WorkflowAgentBridge(
                session,
                gate,
                relay,
                approvals=approvals,
                before_step=session.refresh_group_for_step,
                secrets=secrets,
            ),
            tools=WorkflowToolBridge(session, gate, relay, approvals=approvals, secrets=secrets),
        )

    @property
    def identity(self) -> WorkflowRunIdentity:
        return self._identity

    @property
    def phase(self) -> WorkflowRunPhase:
        return self._phase

    @property
    def parked(self) -> bool:
        """Whether it was put away while it waits, and its process is only going down."""
        return self._parked

    @property
    def started_at(self) -> int:
        """When the run was admitted, in Unix epoch milliseconds."""
        return self._started_at

    @property
    def session_id(self) -> str:
        """The session the run was started in."""
        return self._sink.session_id

    @property
    def records(self) -> list[WorkflowEventRecord]:
        """Every record the run has published, oldest first."""
        return self._sink.records

    def _transition_to(self, phase: WorkflowRunPhase) -> None:
        if not self._phase.is_terminal:
            self._phase = phase

    def start_drain(self) -> None:
        self._drain_task = background.daemon(
            self.drain(), name=f"workflow-drain-{self._identity.workflow_run_id}"
        )

    async def drain(self) -> None:
        """Publish each event; answer each ``agent_request`` concurrently.

        The script is blocked on an agent call until it gets the reply, so
        the drain keeps reading while the answer is worked out.
        """
        try:
            async for event in self._process.events():
                if isinstance(event, AgentRequestEvent):
                    self._start_answer("agent", event.payload.id, self._answer(event))
                    continue
                if isinstance(event, ToolRequestEvent):
                    self._start_answer("tool", event.payload.id, self._answer_tool(event))
                    continue
                if isinstance(event, TimerRequestEvent):
                    self._start_answer("timer", event.payload.id, self._answer_timer(event))
                    continue
                if isinstance(event, WaitRequestEvent):
                    self._start_answer("wait", event.payload.id, self._open_wait(event.payload))
                    continue
                if isinstance(event, ParkableEvent):
                    self._note_parkable(event.payload.parkable)
                    continue
                if isinstance(event, WorkflowHaltedEvent):
                    await self._stop_for_attention(event.payload.reason)
                    continue
                await self._sink.publish(WorkflowEventRecord.from_event(self._identity, event))
                self._settle(event)
        except asyncio.CancelledError:
            raise
        except Exception:  # the drain is a task boundary: log it so finish() still ends the run
            logger.exception("workflow stdout drain failed for %s", self._identity.workflow_run_id)

    def _settle(self, event: WorkflowRuntimeEvent) -> None:
        match event:
            case WorkflowFailedEvent():
                self._failed_step = event.payload.step
                self._transition_to(event.phase)
            case WorkflowCompletedEvent():
                self._transition_to(event.phase)

    # ── Answering the script's calls ──────────────────────────────

    def _start_answer(self, what: str, call_id: str, answer: Awaitable[None]) -> None:
        task = background.daemon(
            answer, name=f"workflow-{what}-{self._identity.workflow_run_id}-{call_id}"
        )
        self._answers.add(task)
        task.add_done_callback(self._answers.discard)

    async def _answer(self, request: AgentRequestEvent) -> None:
        if not await self._begin(request.payload.step):
            return
        await self._reply(request.payload.step, await self._bridge.answer(request))

    async def _answer_tool(self, request: ToolRequestEvent) -> None:
        if not await self._begin(request.payload.step):
            return
        if self._tools is None:
            reply = AgentResponseMessage.refusal(request.payload.id, "tool() is not served here")
        else:
            reply = await self._tools.answer(request)
        await self._reply(request.payload.step, reply)

    async def _answer_timer(self, request: TimerRequestEvent) -> None:
        if await self._begin(request.payload.step):
            await self._reply(
                request.payload.step, AgentResponseMessage.success(request.payload.id, None)
            )

    async def _begin(self, step: StepStart | None) -> bool:
        """Keep that ``step`` begins; ``False`` when it could not be kept, and must not begin."""
        if self._checkpoint is None or step is None:
            return True
        if self._process.returncode is not None or self._closing or self._attention:
            # Asked for just before the process went: it never began.
            return False
        try:
            await self._checkpoint.begin(step)
        except WorkflowSaveError as exc:
            await self._stop_unsaved(exc)
            return False
        return True

    async def _reply(self, step: StepStart | None, reply: AgentResponseMessage) -> None:
        """Tell the script what its call came to, once a durable run has kept it."""
        if self._checkpoint is None or step is None:
            sent = await self._process.send(reply)
        else:
            try:
                sent = await self._checkpoint.finish(step, reply, self._process.send)
            except WorkflowSaveError as exc:
                await self._stop_unsaved(exc)
                return
        if not sent:
            logger.warning(
                "agent response for %s dropped: subprocess stdin closed",
                self._identity.workflow_run_id,
            )

    # ── Waiting ───────────────────────────────────────────────────

    @property
    def _is_going(self) -> bool:
        """Whether the script is there to be told anything."""
        return not (
            self._parked
            or self._closing
            or self._attention
            or self._phase is not WorkflowRunPhase.RUNNING
            or self._process.returncode is not None
        )

    async def _open_wait(self, asked: WaitRequestPayload) -> None:
        """Keep a wait and tell the windows of it, or go on at once from one settled meanwhile."""
        checkpoint = self._checkpoint
        async with self._waits_lock:
            if checkpoint is None or not self._is_going:
                return
            try:
                wait = await checkpoint.open_wait(asked.step, asked.request)
            except WorkflowSaveError as exc:
                await self._stop_unsaved(exc)
                return
            self._waiting[asked.step.name] = asked
            await self._sink.publish(
                WorkflowEventRecord.added(
                    self._identity,
                    "workflow_wait_opened",
                    WorkflowWaitOpenedPayload.opened(asked.id, wait),
                )
            )
            if not wait.is_open:
                await self._tell_wait(wait)
        # Whoever keeps the time looks at when the next wait is due.
        ActivityRegistry.shared().rearm()

    async def wait_settled(self, name: str) -> bool:
        """Tell the script what its wait ``name`` came to; ``False`` when it is not there to hear."""
        async with self._waits_lock:
            if self._checkpoint is None or not self._is_going:
                return False
            # One the script has not reached again yet is read when it does.
            if name in self._waiting:
                wait = await self._checkpoint.wait(name)
                if wait is not None and not wait.is_open:
                    await self._tell_wait(wait)
            return True

    async def _tell_wait(self, wait: WaitRecord) -> None:
        asked = self._waiting.pop(wait.name)
        # The script goes on: it says anew when it only waits again.
        self._note_parkable(False)
        await self._reply(asked.step, WaitReply.of(asked.id, wait))

    def _note_parkable(self, parkable: bool) -> None:
        self._parkable = parkable
        self._idle_round += 1
        if self._park_timer is not None:
            self._park_timer.cancel()
            self._park_timer = None
        if parkable and self._checkpoint is not None:
            self._park_timer = background.daemon(
                self._time_parking(self._idle_round),
                name=f"workflow-park-{self._identity.workflow_run_id}",
            )

    async def _time_parking(self, idle_round: int) -> None:
        await asyncio.sleep(PARK_AFTER_SECONDS)
        # From here on it is not to be cancelled: what is written must be known.
        self._park_timer = None
        async with self._waits_lock:
            if idle_round == self._idle_round and self._is_going:
                await self._park()
        if self._parked:
            await self._process.kill()
        elif idle_round == self._idle_round and self._is_going:
            # A wait was settled but not told yet, or is still being kept: look again.
            self._note_parkable(True)

    async def _park(self) -> None:
        """Put the run away, unless a wait was settled this very moment. Holds the waits lock."""
        if self._checkpoint is None:
            return
        # Said before it is so: an igni that dies in between leaves the row
        # running, and the run is continued and says it waits again.
        await self._sink.publish(
            WorkflowEventRecord.added(
                self._identity, "workflow_waiting", WorkflowWaitingPayload(waits=[*self._waiting])
            )
        )
        try:
            self._parked = await self._checkpoint.park()
        except WorkflowSaveError as exc:
            await self._stop_unsaved(exc)

    # ── Stopping ──────────────────────────────────────────────────

    async def _stop_unsaved(self, exc: WorkflowSaveError) -> None:
        """A step could not be kept: going on could work it twice."""
        logger.error("workflow %s stopped: %s", self._identity.workflow_run_id, exc)
        if isinstance(exc, StaleClaimError):
            self._lost = True
        await self._stop_for_attention(f"what the workflow did could not be saved: {exc}")

    async def _stop_for_attention(self, reason: str) -> None:
        if not self._phase.is_terminal and not self._attention:
            self._attention = reason
        await self._process.kill()

    async def close(self) -> None:
        """igni is closing: a durable run stops where it is, any other is cancelled."""
        if self._checkpoint is None:
            await self.cancel()
            return
        async with self._waits_lock:
            if self._parkable and self._is_going:
                await self._park()
            self._closing = True
        await self._process.kill()

    async def cancel(self) -> WorkflowCancelOutcome:
        """Stop the run, unless its process has already exited or it was put away."""
        if self._process.returncode is not None:
            return WorkflowCancelOutcome.ALREADY_EXITED
        async with self._waits_lock:
            if self._parked:
                return WorkflowCancelOutcome.NOT_LIVE
            self._transition_to(WorkflowRunPhase.CANCELLING)
        await self._process.stop()
        return WorkflowCancelOutcome.CANCELLED

    async def finish(self) -> None:
        """Wait for the process to exit and end the run on a terminal record."""
        exit_code = await self._process.wait()
        if self._drain_task is not None:
            with contextlib.suppress(asyncio.TimeoutError, asyncio.CancelledError):
                await asyncio.wait_for(self._drain_task, timeout=DRAIN_FLUSH_SECONDS)
        if self._checkpoint is not None:
            await self._stop_answers()
            async with self._waits_lock:
                self._note_parkable(False)
                if not self._parked:
                    await self._settle_durable(self._checkpoint, exit_code)
        elif not self._phase.is_terminal:
            # Exited without a terminal event: crashed, killed, or cancelled.
            self._transition_to(self._exit_phase(exit_code))
            await self._sink.publish(
                WorkflowEventRecord.synthetic(self._identity, self._phase, exit_code)
            )
        if self._drain_task is not None and not self._drain_task.done():
            self._drain_task.cancel()

    async def _stop_answers(self) -> None:
        """Stop the calls still being worked: nothing is left to tell, and their steps stay begun."""
        answers = list(self._answers)
        for answer in answers:
            answer.cancel()
        if answers:
            await asyncio.wait(answers)

    async def _settle_durable(self, checkpoint: WorkflowCheckpoint, exit_code: int) -> None:
        """Say where a durable run stands now that its process is gone.

        The event goes out before the row is written: an igni that dies in
        between leaves the row running, and the run is continued and says so.
        """
        if self._lost:
            return
        try:
            match self._phase:
                case WorkflowRunPhase.COMPLETED:
                    await checkpoint.settle(DurableRunState.COMPLETED)
                case WorkflowRunPhase.CANCELLED:
                    await checkpoint.settle(DurableRunState.CANCELLED)
                case WorkflowRunPhase.FAILED:
                    await checkpoint.settle(DurableRunState.FAILED, failed_step=self._failed_step)
                case WorkflowRunPhase.CANCELLING:
                    self._transition_to(WorkflowRunPhase.CANCELLED)
                    await self._sink.publish(
                        WorkflowEventRecord.synthetic(self._identity, self._phase, exit_code)
                    )
                    await checkpoint.settle(DurableRunState.CANCELLED)
                case _ if self._closing:
                    await checkpoint.let_go()
                case _:
                    await self._ask_for_attention(checkpoint, exit_code)
        except WorkflowSaveError as exc:
            # The row still says running, so the run is continued from what was kept.
            logger.error(
                "where workflow %s stands was not saved: %s", self._identity.workflow_run_id, exc
            )

    async def _ask_for_attention(self, checkpoint: WorkflowCheckpoint, exit_code: int) -> None:
        reason = self._attention or (
            f"the workflow's process stopped unexpectedly (exit code {exit_code})"
        )
        uncertain = [step for step in await checkpoint.steps() if step.is_uncertain]
        await self._sink.publish(
            WorkflowEventRecord.added(
                self._identity,
                "workflow_needs_attention",
                WorkflowAttentionPayload(
                    reason=reason, steps=[WorkflowUncertainStep.of(step) for step in uncertain]
                ),
            )
        )
        await checkpoint.settle(DurableRunState.NEEDS_ATTENTION, detail=reason)

    def _exit_phase(self, exit_code: int) -> WorkflowRunPhase:
        if self._phase is WorkflowRunPhase.CANCELLING:
            return WorkflowRunPhase.CANCELLED
        return WorkflowRunPhase.FAILED if exit_code != 0 else WorkflowRunPhase.COMPLETED
