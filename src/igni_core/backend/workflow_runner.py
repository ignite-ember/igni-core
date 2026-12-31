"""Workflow runner — run ``.igni/workflows/*.mjs`` through one RPC router.

:class:`WorkflowRunner` starts, cancels, reads back and closes the runs
started through one :class:`RpcRouter`. It finds a workflow with
:class:`WorkflowDiscovery`, spawns it with :class:`WorkflowRuntime`, and
admits the resulting :class:`WorkflowRun` to a
:class:`WorkflowRunRegistry`, which keeps it until it ends. A workflow whose
``meta`` says ``durable`` is kept step by step in a :class:`WorkflowStore`, and
:meth:`WorkflowRunner.resume` and :meth:`WorkflowRunner.recover` continue it.
What such a run waits for is answered with :meth:`WorkflowRunner.answer`, and
:meth:`WorkflowRunner.go_on` continues it once a wait is settled.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import TYPE_CHECKING

from igni_core.backend.schemas_workflow_events import (
    InterruptedCallPayload,
    WorkflowAttentionPayload,
    WorkflowEventRecord,
    WorkflowReplayMessage,
    WorkflowResumedPayload,
    WorkflowUncertainStep,
)
from igni_core.backend.schemas_workflow_runs import (
    RETRYABLE_STATES,
    WorkflowEventsPage,
    WorkflowEventsRequest,
    WorkflowResumeRequest,
    WorkflowRetryRequest,
    WorkflowRunDetail,
    WorkflowRunState,
    WorkflowRunSummary,
)
from igni_core.backend.schemas_workflow_waits import (
    WorkflowAnswerRequest,
    WorkflowAnswerResponse,
    WorkflowWait,
)
from igni_core.backend.schemas_workflows import (
    WorkflowCancelOutcome,
    WorkflowMeta,
    WorkflowMetaEnvelope,
    WorkflowRunIdentity,
    WorkflowRunPhase,
    WorkflowRunRequest,
    WorkflowStartResult,
)
from igni_core.backend.workflow_checkpoint import WorkflowCheckpoint
from igni_core.backend.workflow_discovery import WorkflowDiscovery
from igni_core.backend.workflow_run import WorkflowEventSink, WorkflowRun
from igni_core.backend.workflow_run_reader import WorkflowRunReader
from igni_core.backend.workflow_run_registry import WorkflowRunRegistry
from igni_core.backend.workflow_run_retention import WorkflowRunRetention
from igni_core.backend.workflow_runtime_process import RUNTIME_PATH, WorkflowRuntime
from igni_core.core.activity.background import BackgroundTasks
from igni_core.core.config.group_policy.gate import RunGate
from igni_core.core.config.organisation_policy import OrganisationPolicy
from igni_core.core.sandbox_approvals.in_effect import ApprovalsInEffect
from igni_core.core.shell_secrets.holder import ShellSecrets
from igni_core.core.shell_secrets.use_report import SecretUseReporter
from igni_core.core.workflows.owner import RunOwner
from igni_core.core.workflows.records import DurableRun, DurableRunState, StepRecord, StepState
from igni_core.core.workflows.store import WorkflowSaveError, WorkflowStore
from igni_core.core.workflows.waits import WaitAnswer, WaitRecord, WaitState

if TYPE_CHECKING:
    from igni_core.backend.push_bridge import PushNotificationBridge
    from igni_core.core.session.core import Session


logger = logging.getLogger(__name__)


class WorkflowRunner:
    """Start, cancel and close the workflow runs of one router.

    Each :class:`RpcRouter` builds one and hands it to the RPC handlers on
    :class:`RpcHandlerContext`. The session a run belongs to is given per
    call, because each RPC is routed to its session as it arrives.
    """

    def __init__(
        self,
        *,
        discovery: WorkflowDiscovery,
        runtime: WorkflowRuntime,
        push: PushNotificationBridge,
        registry: WorkflowRunRegistry,
        gate: RunGate,
        store: WorkflowStore | None = None,
    ) -> None:
        self._discovery = discovery
        self._runtime = runtime
        self._push = push
        self._registry = registry
        self._reader = WorkflowRunReader(registry)
        self._retention = WorkflowRunRetention()
        # The run gate of the backend process: while it is closed, no
        # workflow run may start an agent call.
        self._gate = gate
        # Where durable runs are kept; without one, a durable workflow is refused.
        self._store = store
        # Durable runs being started or continued, whose process is not up yet.
        self._starting: set[str] = set()
        # The runs being told that a wait of theirs was settled.
        self._going_on: set[asyncio.Task[None]] = set()
        self._closed = False

    @classmethod
    def for_project(
        cls,
        *,
        project_dir: Path,
        push: PushNotificationBridge,
        gate: RunGate,
        group_dir: Callable[[], Path | None] | None = None,
        store: WorkflowStore | None = None,
    ) -> WorkflowRunner:
        runtime = WorkflowRuntime(runtime_path=RUNTIME_PATH, cwd=project_dir)
        return cls(
            discovery=WorkflowDiscovery.for_project(
                project_dir, group_dir=group_dir, runtime=runtime
            ),
            runtime=runtime,
            push=push,
            registry=WorkflowRunRegistry(tasks=BackgroundTasks.shared()),
            gate=gate,
            store=store,
        )

    @property
    def store(self) -> WorkflowStore | None:
        """Where the durable runs of this runner's project are kept."""
        return self._store

    async def list_workflows(self) -> list[WorkflowMetaEnvelope]:
        """The workflows there are; igni server is told those that name secrets."""
        found = await self._discovery.list_workflows()
        SecretUseReporter.shared().workflows([(env.meta.name, env.meta.secrets) for env in found])
        return found

    def is_live(self, workflow_run_id: str) -> bool:
        return workflow_run_id in self._registry

    def has_live_runs(self) -> bool:
        return len(self._registry) > 0 or bool(self._starting)

    def works_on(self, workflow_run_id: str) -> bool:
        """Whether the run is live here, or about to be."""
        return workflow_run_id in self._registry or workflow_run_id in self._starting

    def state_of(self, *, session: Session, workflow_run_id: str) -> WorkflowRunState | None:
        """Where a run of ``session`` stands; ``None`` when it has no such run."""
        if workflow_run_id in self._starting:
            return "running"
        try:
            return self._reader.get(session, workflow_run_id).state
        except LookupError:
            return None

    async def run(
        self, *, request: WorkflowRunRequest, session: Session, retry_of: str = ""
    ) -> WorkflowStartResult:
        """Start a run and return its id at once; its events follow as pushes.

        The FE creates a ``ChatItem`` keyed by the id and folds the
        ``workflow_event`` pushes into it.
        """
        # Before the lookup: without node every probe fails, and the person
        # would be told the workflow does not exist.
        refusal = self._runtime.preflight()
        if refusal is not None:
            return refusal
        envelope = await self._discovery.resolve(request.name)
        if envelope is None:
            return self._discovery.refuse_missing(request.name)

        durable = envelope.meta.durable is True
        if durable and self._store is None:
            return WorkflowStartResult.runtime_missing(
                f"{request.name} is durable, and this session keeps no durable runs"
            )
        await self._make_room(session)
        identity = WorkflowRunIdentity.new(request.name)
        approvals = None
        if request.approvals is not None:
            OrganisationPolicy.refresh(session.settings)
            why = ApprovalsInEffect.run_refusal(request.approvals)
            if why is not None:
                return WorkflowStartResult.approvals_refused(why)
            approvals = ApprovalsInEffect.grant(request.approvals, identity.workflow_run_id)
        secrets = request.secrets if request.secrets is not None else envelope.meta.secrets
        missing = ShellSecrets.missing(secrets or [])
        if missing:
            return WorkflowStartResult.secrets_missing(missing)
        if durable and self._store is not None:
            run = DurableRun.new(
                workflow_run_id=identity.workflow_run_id,
                session_id=session.session_id,
                name=request.name,
                script=self._discovery.script_of(envelope),
                args=request.args,
                approvals=request.approvals,
                secrets=secrets,
                retry_of=retry_of,
                started_at=self._store.now_ms(),
            )
            self._starting.add(run.workflow_run_id)
            try:
                run = await self._store.create(run)
                await self._launch(run, envelope, session, self._store)
            finally:
                self._starting.discard(run.workflow_run_id)
            return WorkflowStartResult.started(identity)
        process = await self._runtime.start(
            identity,
            envelope,
            session_id=session.session_id,
            args=request.args,
            retry_of=retry_of,
            secrets=secrets,
        )
        self._registry.admit(
            WorkflowRun.for_session(
                identity=identity,
                process=process,
                session=session,
                push=self._push,
                gate=self._gate,
                approvals=approvals,
                secrets=secrets,
            )
        )
        return WorkflowStartResult.started(identity)

    async def _make_room(self, session: Session) -> None:
        """Drop the oldest runs past the cap: never one that has not ended."""
        going = {run.identity.workflow_run_id for run in self._registry.live()}
        if self._store is None:
            self._retention.make_room(session, going)
            return
        try:
            kept = await self._store.in_state(
                *(state for state in DurableRunState if not state.has_ended)
            )
            going |= {run.workflow_run_id for run in kept}
            await self._store.forget(self._retention.make_room(session, going))
        except WorkflowSaveError as exc:
            # A run too many for a while; one dropped while it waits is lost.
            logger.warning("old workflow runs were not dropped: %s", exc)

    # ── Durable runs ──────────────────────────────────────────────

    async def _launch(
        self,
        run: DurableRun,
        envelope: WorkflowMetaEnvelope,
        session: Session,
        store: WorkflowStore,
        steps: Iterable[StepRecord] = (),
        sink: WorkflowEventSink | None = None,
    ) -> None:
        """Start ``run``'s process, from ``steps`` when it is continued, and admit it."""
        identity = WorkflowRunIdentity(workflow_run_id=run.workflow_run_id, name=run.name)
        checkpoint = WorkflowCheckpoint(store, run)
        try:
            process = await self._runtime.start(
                identity,
                envelope,
                session_id=run.session_id,
                args=run.args,
                retry_of=run.retry_of,
                secrets=run.secrets,
                replay=WorkflowReplayMessage.of(run, list(steps)),
            )
        except OSError as exc:
            if sink is None:
                # Never started: whoever asked is told, and nothing is left to continue.
                await checkpoint.settle(DurableRunState.CANCELLED)
                raise
            await self._set_aside(checkpoint, sink, f"the workflow could not be started: {exc}")
            raise
        self._registry.admit(
            WorkflowRun.for_session(
                identity=identity,
                process=process,
                session=session,
                push=self._push,
                gate=self._gate,
                approvals=(
                    ApprovalsInEffect.grant(run.approvals, run.workflow_run_id)
                    if run.approvals is not None
                    else None
                ),
                secrets=run.secrets,
                checkpoint=checkpoint,
                sink=sink,
            )
        )

    async def resume(
        self, *, request: WorkflowResumeRequest, session: Session
    ) -> WorkflowStartResult:
        """Continue a durable run a person decided about; ``ValueError`` when it may not go on."""
        store = self._store
        run = await store.get(request.workflow_run_id) if store is not None else None
        if store is None or run is None or run.session_id != session.session_id:
            # Raises when the session has no such run at all.
            self._reader.get(session, request.workflow_run_id)
            raise ValueError(
                f"workflow run {request.workflow_run_id} is not durable: it can only be tried "
                "again from the top"
            )
        if run.state not in (DurableRunState.FAILED, DurableRunState.NEEDS_ATTENTION):
            raise ValueError(
                f"workflow run {run.workflow_run_id} is {run.state}; only a run that failed or "
                "needs attention is continued"
            )
        refusal = self._runtime.preflight()
        if refusal is not None:
            return refusal
        if why := self._gate.reason or self._cannot_continue(run):
            raise ValueError(why)

        decided = {decision.step: decision for decision in request.steps}
        steps = await store.steps(run.workflow_run_id)
        self._check_decisions(run, steps, set(decided))
        again = [name for name, decision in decided.items() if decision.action == "rerun"]
        if run.state is DurableRunState.FAILED:
            if not any(s.name == run.failed_step and s.state is StepState.FAILED for s in steps):
                raise ValueError(
                    f"workflow run {run.workflow_run_id} failed in its own script, not in a step: "
                    "continuing it would only fail again; try it again from the top"
                )
            again.append(run.failed_step)
        finished = {
            name: decision.result
            for name, decision in decided.items()
            if decision.action == "finished"
        }
        if finished and not await store.supply(run, finished):
            raise ValueError(f"workflow run {run.workflow_run_id} has already been continued")
        if not await self._continue(run, session, store, again=again):
            raise ValueError(f"workflow run {run.workflow_run_id} has already been continued")
        return WorkflowStartResult.started(
            WorkflowRunIdentity(workflow_run_id=run.workflow_run_id, name=run.name)
        )

    @staticmethod
    def _check_decisions(run: DurableRun, steps: list[StepRecord], decided: set[str]) -> None:
        """Each step that may have happened is decided about, and no other."""
        uncertain = {step.name for step in steps if step.is_uncertain}
        if missing := sorted(uncertain - decided):
            raise ValueError(
                f"igni stopped during {', '.join(missing)} of workflow run {run.workflow_run_id}: "
                "say for each whether to run it again or what it came to"
            )
        if unknown := sorted(decided - uncertain):
            raise ValueError(
                f"workflow run {run.workflow_run_id} has no undecided step {', '.join(unknown)}"
            )

    async def recover(self, run: DurableRun, session: Session) -> bool:
        """Continue a run igni stopped under, as far as igni may by itself.

        ``False`` when it was left as it is: another igni took it, or no run may
        start here now.
        """
        if self._store is None or self._gate.reason or self.works_on(run.workflow_run_id):
            return False
        logger.info("continuing workflow run %s of %s", run.workflow_run_id, run.session_id)
        return await self._continue(run, session, self._store)

    def outlives_igni(self, *, session: Session, workflow_run_id: str) -> bool:
        """Whether the run is durable and not over, so that the next start goes on with it."""
        try:
            run = self._reader.get(session, workflow_run_id)
        except LookupError:
            return False
        return run.durable and run.state in {"running", "waiting", "needs_attention"}

    # ── What a run waits for ──────────────────────────────────────

    async def waits(self, *, session: Session) -> list[WorkflowWait]:
        """What the durable runs of ``session`` wait for, oldest first."""
        if self._store is None:
            return []
        return [
            WorkflowWait.of_run(run, wait)
            for run, wait in await self._store.open_waits(session.session_id)
        ]

    async def answer(
        self, *, request: WorkflowAnswerRequest, session: Session, by: str
    ) -> WorkflowAnswerResponse:
        """Take a person's answer and let the run go on; ``ValueError`` when it is not taken.

        The answer is kept before anything goes on from it, and only the first is.
        """
        run_id, key = request.workflow_run_id, request.key
        store = self._store
        run = await store.get(run_id) if store is not None else None
        wait = await store.wait(run_id, key) if store is not None and run is not None else None
        if (
            store is None
            or run is None
            or wait is None
            or run.session_id != session.session_id
            or wait.request.kind != "ask"
        ):
            raise ValueError(f"workflow run {run_id} of this session asks no question {key!r}")
        if request.option not in wait.request.options:
            raise ValueError(
                f"{request.option!r} is no answer to {key!r}: it takes "
                + ", ".join(repr(option) for option in wait.request.options)
            )
        answer = WaitAnswer(option=request.option, comment=request.comment)
        if not await store.answer(run_id, key, answer, by=by, via="window"):
            raise ValueError(self._too_late(await store.wait(run_id, key), key))
        # Busy until the run is, so a VM is not put away between the two.
        task = BackgroundTasks.shared().start(
            self._heard(run_id, key, session),
            holder=f"workflow:{run_id}",
            reason="continuing a workflow",
        )
        self._going_on.add(task)
        task.add_done_callback(self._going_on.discard)
        return WorkflowAnswerResponse(workflow_run_id=run_id, key=key, option=request.option)

    @staticmethod
    def _too_late(wait: WaitRecord | None, key: str) -> str:
        if wait is None or wait.state is WaitState.CANCELLED:
            return f"the run that asked {key!r} has ended"
        if wait.state is WaitState.RESOLVED:
            option = wait.answer.option if wait.answer is not None else ""
            by = f" by {wait.answered_by}" if wait.answered_by else ""
            return f"{key!r} is already answered: {option!r}{by}"
        return f"the time to answer {key!r} has passed"

    async def _heard(self, workflow_run_id: str, key: str, session: Session) -> None:
        try:
            await self.go_on(workflow_run_id, key, session)
        except Exception:  # noqa: BLE001 — the answer is kept: whoever keeps the time tries again
            logger.exception("continuing workflow run %s failed", workflow_run_id)

    async def go_on(self, workflow_run_id: str, key: str, session: Session) -> None:
        """Go on from the wait ``key``, which was settled: the live script hears it, or is started."""
        live = self._registry.get(workflow_run_id)
        if live is not None:
            if await live.wait_settled(key) or not live.parked:
                return
            await self._registry.ended(workflow_run_id)
        if self._store is None or self._closed or self._gate.reason:
            return
        run = await self._store.get(workflow_run_id)
        if run is not None and run.state is DurableRunState.WAITING:
            await self._continue(run, session, self._store)

    async def _continue(
        self,
        run: DurableRun,
        session: Session,
        store: WorkflowStore,
        *,
        again: Iterable[str] = (),
    ) -> bool:
        """Take ``run`` over and start it from its steps, or set it aside for a person."""
        self._starting.add(run.workflow_run_id)
        try:
            claimed = await store.claim(run, again=again)
            if claimed is None:
                return False
            # Read once the run is ours: until then its last owner may have finished a step.
            steps = await store.steps(run.workflow_run_id)
            sink = WorkflowEventSink(
                session, self._push, earlier=self._reader.records(session, run.workflow_run_id)
            )
            identity = WorkflowRunIdentity(workflow_run_id=run.workflow_run_id, name=run.name)
            await self._tell_interrupted(identity, sink, steps)
            checkpoint = WorkflowCheckpoint(store, claimed)
            uncertain = [step for step in steps if step.is_uncertain]
            why = self._cannot_continue(claimed)
            refusal = self._runtime.preflight()
            if not why and refusal is not None:
                why = refusal.reason
            if not why and uncertain:
                why = "igni stopped while a step was working, and it may or may not have happened"
            if why:
                await self._set_aside(checkpoint, sink, why, uncertain)
                return True
            await sink.publish(
                WorkflowEventRecord.added(
                    identity,
                    "workflow_resumed",
                    WorkflowResumedPayload(continuation=claimed.claim - 1),
                )
            )
            # A chat connects its servers on its first turn, which may not have been here.
            await session.startup.ensure_mcp()
            envelope = WorkflowMetaEnvelope(
                meta=WorkflowMeta(name=run.name, durable=True), path=f"{run.name}.mjs"
            )
            await self._launch(claimed, envelope, session, store, steps, sink)
            return True
        finally:
            self._starting.discard(run.workflow_run_id)

    @staticmethod
    def _cannot_continue(run: DurableRun) -> str:
        """Why this igni cannot replay ``run``, or ``""``."""
        if not run.is_readable:
            return (
                "the run was kept by another version of igni, which this one cannot continue "
                f"(format {run.format_version})"
            )
        if missing := ShellSecrets.missing(run.secrets or []):
            return "the run names secrets this VM does not hold: " + ", ".join(missing)
        return ""

    @staticmethod
    async def _set_aside(
        checkpoint: WorkflowCheckpoint,
        sink: WorkflowEventSink,
        reason: str,
        uncertain: Iterable[StepRecord] = (),
    ) -> None:
        """Leave the run to a person, saying why."""
        run = checkpoint.run
        await sink.publish(
            WorkflowEventRecord.added(
                WorkflowRunIdentity(workflow_run_id=run.workflow_run_id, name=run.name),
                "workflow_needs_attention",
                WorkflowAttentionPayload(
                    reason=reason, steps=[WorkflowUncertainStep.of(step) for step in uncertain]
                ),
            )
        )
        await checkpoint.settle(DurableRunState.NEEDS_ATTENTION, detail=reason)

    @staticmethod
    async def _tell_interrupted(
        identity: WorkflowRunIdentity, sink: WorkflowEventSink, steps: list[StepRecord]
    ) -> None:
        """End, for the windows, the calls the last process went down with."""
        finished = {step.call_id for step in steps if step.state.has_outcome}
        for kind in ("agent", "tool"):
            open_calls: dict[str, str] = {}
            for record in sink.records:
                call_id = str(record.payload.get("id", ""))
                if record.type == f"{kind}_started":
                    open_calls[call_id] = str(record.payload.get("label", ""))
                elif record.type == f"{kind}_completed":
                    open_calls.pop(call_id, None)
            for call_id, label in open_calls.items():
                # One that did finish says so itself when it is replayed.
                if call_id not in finished:
                    await sink.publish(
                        WorkflowEventRecord.added(
                            identity,
                            f"{kind}_completed",
                            InterruptedCallPayload(id=call_id, label=label),
                        )
                    )

    async def retry(
        self, *, request: WorkflowRetryRequest, session: Session
    ) -> WorkflowStartResult:
        """Run an ended run again from the top, with its workflow and input; ``ValueError`` if it may not.

        A durable run is tried again as a new run, beside the old one, which keeps its steps.
        """
        old = self._reader.get(session, request.workflow_run_id)
        if old.state not in RETRYABLE_STATES:
            raise ValueError(
                f"workflow run {request.workflow_run_id} is {old.state}; only a failed, "
                "cancelled or interrupted run is tried again"
            )
        again = WorkflowRunRequest(
            name=old.name, args=old.args, approvals=request.approvals, secrets=old.secrets
        )
        return await self.run(request=again, session=session, retry_of=old.workflow_run_id)

    async def cancel(
        self, workflow_run_id: str, session: Session | None = None
    ) -> WorkflowCancelOutcome:
        """Stop a live run, or end a durable one of ``session`` that no process works on."""
        outcome = await self._registry.cancel(workflow_run_id)
        if outcome is not WorkflowCancelOutcome.NOT_LIVE or self._store is None or session is None:
            return outcome
        run = await self._store.get(workflow_run_id)
        if run is None or run.session_id != session.session_id or run.state.has_ended:
            return outcome
        if run.state is DurableRunState.RUNNING and (
            run.owner not in ("", RunOwner.ID) or self.works_on(workflow_run_id)
        ):
            # Another igni works on it, or this one is about to.
            return outcome
        if not await self._store.cancel(run):
            return outcome
        sink = WorkflowEventSink(
            session, self._push, earlier=self._reader.records(session, workflow_run_id)
        )
        await sink.publish(
            WorkflowEventRecord.synthetic(
                WorkflowRunIdentity(workflow_run_id=workflow_run_id, name=run.name),
                WorkflowRunPhase.CANCELLED,
                None,
            )
        )
        return WorkflowCancelOutcome.CANCELLED

    def read_run(self, *, session: Session, workflow_run_id: str) -> WorkflowRunDetail:
        """One run of ``session`` as far as it has gone; raises ``LookupError`` for none."""
        return self._reader.get(session, workflow_run_id)

    def list_runs(self, *, session: Session) -> list[WorkflowRunSummary]:
        """The runs of ``session``, newest first."""
        return self._reader.runs(session)

    def read_events(
        self, *, session: Session, request: WorkflowEventsRequest
    ) -> WorkflowEventsPage:
        """A run's events after a point; raises ``LookupError`` for no such run."""
        return self._reader.events(session, request)

    async def close(self) -> None:
        """End every live run, a durable one excepted: it stops where it is, to be continued."""
        self._closed = True
        going_on = list(self._going_on)
        for task in going_on:
            task.cancel()
        await asyncio.gather(*going_on, return_exceptions=True)
        await self._registry.close_all()
