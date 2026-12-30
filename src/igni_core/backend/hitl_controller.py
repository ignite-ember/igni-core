"""HITL (human-in-the-loop) resolution for one session.

:class:`HitlController` owns the session's approval flow: it answers
the requirements a pause left (:meth:`HitlController.resolve_batch`),
continues the run they paused, drives each team stream through a
:class:`HITLStreamMultiplexer`, and finishes what a previous backend
was continuing when it died. Its collaborators each own one part:

* :class:`AgnoDecisionApplier` — ``req.confirm()`` / ``req.reject()``.
* :class:`HitlPermissions` — permission checks and the sticky choices
  persisted as rules (``controller.permissions``).
* :class:`PauseHandler` — a paused team event into a ``RunPaused``.
* :class:`RunHistory` — closing Agno's stored run after a restart.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Callable
from typing import TYPE_CHECKING, Any

from igni_core.backend.agno_decision_applier import AgnoDecisionApplier
from igni_core.backend.approval_binder import ApprovalBinder
from igni_core.backend.cold_spawn_resume import ColdSpawnResume
from igni_core.backend.docchain_approvals import DocChainApprovals
from igni_core.backend.hitl_permissions import HitlPermissions
from igni_core.backend.hitl_stream_mux import HITLStreamMultiplexer
from igni_core.backend.hitl_tracer import HITLTracer
from igni_core.backend.pause_handler import PauseHandler
from igni_core.backend.pending_requirements_store import PendingRequirementsStore
from igni_core.backend.schemas_hitl import (
    HitlAnswerCheck,
    PausedRun,
    RequirementTool,
    ResolvedBatch,
    RunRequirement,
    StreamFactory,
)
from igni_core.backend.schemas_pause import PauseHandleResult
from igni_core.core.activity.background import BackgroundTasks
from igni_core.core.approvals.approved_actions import ActionBinding
from igni_core.core.approvals.ask_stamp import AskStamp
from igni_core.core.approvals.declined import declined_note, expired_note
from igni_core.core.config.permission_eval import PermissionDecision
from igni_core.core.hitl.editable_call import EditableCall
from igni_core.core.hooks.permission_notices import PermissionNotices
from igni_core.core.observability import OtelRuntime
from igni_core.core.paths import MAIN_AGENT_NAME
from igni_core.core.session.persistence.run_history import RunHistory
from igni_core.core.utils.tool_audit import DecidedBy
from igni_core.protocol import messages as msg
from igni_core.protocol.agno_tool_formatter import AgnoToolEventFormatter

if TYPE_CHECKING:
    from igni_core.core.session import Session

logger = logging.getLogger(__name__)

_HITL_LLM_LOGGER = logging.getLogger("igni_core.llm_calls")

#: Stateless, so one is shared by every controller.
_DECISION_APPLIER = AgnoDecisionApplier()
#: Names and argument lines for the cards of declined calls, as the stream's.
_TOOL_FORMATTER = AgnoToolEventFormatter()


class HitlController:
    """HITL resolution for a single session (see the module docstring).

    ``stream_factory`` is how a continued run's stream is driven to
    the window. By default it is :meth:`stream_with_subagent`; a test
    passes its own to watch the stream without a multiplexer.
    """

    #: What the session is told about a main-agent run cut off while it
    #: was being continued.
    INTERRUPTED_RUN = (
        "A run was interrupted: igni restarted while it was continuing after "
        "its approval was answered. It was not run again — what it did before "
        "the restart may or may not have taken effect. You can carry on the "
        "conversation."
    )

    def __init__(
        self,
        session: Session,
        store: PendingRequirementsStore,
        *,
        stream_factory: StreamFactory | None = None,
        pause_handler: PauseHandler | None = None,
        tracer: HITLTracer | None = None,
    ) -> None:
        self._session = session
        self._store = store
        self._stream_factory: StreamFactory = stream_factory or self.stream_with_subagent
        self._notices = PermissionNotices(
            lambda: getattr(session, "hook_executor", None), lambda: session.session_id
        )
        self._pause_handler = pause_handler or PauseHandler(
            evaluator=session.permission_evaluator,
            store=store,
            audit=getattr(session, "tool_audit", None),
            notices=self._notices,
            nobody_to_ask=self._nobody_to_ask,
        )
        self._tracer = tracer or HITLTracer(enabled=False)
        #: The runs an answer is continuing: a mode change leaves their approvals alone.
        self._continuing: set[str] = set()
        #: Holds each confirmed call to the call the person approved.
        self._binder = ApprovalBinder(session)

    def _nobody_to_ask(self) -> bool:
        """An unattended session nobody is connected to: a pause is refused, not put to a person."""
        coordinator = getattr(self._session, "sub_agent_hitl", None)
        return getattr(coordinator, "nobody_to_ask", False) is True

    @property
    def permissions(self) -> HitlPermissions:
        """The session's permission rules, as the HITL flow reads and
        writes them. Built on each use: it holds only the session."""
        return HitlPermissions(self._session)

    # ── Resolution ──────────────────────────────────────────────

    def check_answers(self, decisions: list[msg.HITLDecision]) -> HitlAnswerCheck:
        """Refuse a batch a window may not answer, or say how each request is answered.

        A window may not allow a request at or above the tier from which the
        group pack wants a decision signed on the person's phone: only that
        decision, read from DocChain, allows it (CORE-6), and it never comes
        through here. A window may still reject one. An edit must hold.

        A refused answer refuses the whole batch, so the person can answer
        again: nothing is resolved and every request keeps waiting.
        """
        check = HitlAnswerCheck()
        for d in decisions:
            unsigned = self._signature_refusal(d)
            if unsigned:
                check.errors.append(
                    msg.Error(text=unsigned, code=msg.ErrorCode.SIGNATURE_REQUIRED.value)
                )
                continue
            if d.edited_args is None:
                check.resolved.append(msg.RequirementResolved(requirement_id=d.requirement_id))
                continue
            requirement = self._waiting_requirement(d.requirement_id)
            if requirement is None:
                # Answered elsewhere or withdrawn: ``resolve_batch`` says so as usual.
                check.resolved.append(msg.RequirementResolved(requirement_id=d.requirement_id))
                continue
            why = self._edit_refusal(d, requirement)
            if why:
                check.errors.append(
                    msg.Error(
                        text=f"The edit to {d.requirement_id} was refused: {why}.",
                        code=msg.ErrorCode.EDIT_REFUSED.value,
                    )
                )
                continue
            check.resolved.append(
                msg.RequirementResolved(
                    requirement_id=d.requirement_id,
                    edited=True,
                    original_args=dict(requirement.tool_execution.tool_args or {}),
                    edited_args=dict(d.edited_args),
                )
            )
        if check.errors:
            check.resolved = []
        return check

    def _waiting_requirement(self, req_id: str) -> Any:
        """The requirement ``req_id`` names while it waits: the main team's or a sub-agent's."""
        entry = self._store.entry(req_id)
        if entry is not None:
            return entry.req
        sub = self._session.sub_agent_hitl.pending.entry(req_id)
        if sub is not None and not sub.event.is_set():
            return sub.requirement
        return None

    def _signature_refusal(self, d: msg.HITLDecision) -> str:
        """Why a window may not allow ``d``'s request, or ``""``."""
        if not msg.HITLAction(d.action).is_confirm():
            return ""
        raised = self._raised_with(d.requirement_id)
        if raised is None:
            return ""
        stamp, tool = raised
        if not stamp.needs_a_signature:
            return ""
        needs = (
            f"Allowing {tool} needs a decision signed on a phone: it is tier {stamp.tier}, and the "
            f"group pack wants tier {stamp.signed_from_tier} and up signed there"
        )
        if self._in_docchain(d.requirement_id):
            return f"{needs}. Approve it in igni on your phone, or reject it here."
        return (
            f"{needs}, and this ask is not in DocChain, where a phone could sign it, "
            "so it can only be rejected."
        )

    def _raised_with(self, req_id: str) -> tuple[AskStamp, str] | None:
        """The stamp and tool of the request ``req_id`` names while it waits."""
        entry = self._store.entry(req_id)
        if entry is not None:
            execution = getattr(entry.req, "tool_execution", None)
            tool = str(getattr(execution, "tool_name", "") or "")
            if entry.request is not None:
                return AskStamp.of_request(entry.request), entry.request.tool_name or tool
            args = dict(getattr(execution, "tool_args", None) or {})
            return AskStamp.raise_for(tool, args), tool
        sub = self._session.sub_agent_hitl.pending.entry(req_id)
        if sub is not None and not sub.event.is_set():
            return sub.raised_with, sub.tool_name
        return None

    @staticmethod
    def _in_docchain(req_id: str) -> bool:
        """Whether the ask is kept to publish to DocChain, where the person's phone can sign it."""
        approvals = DocChainApprovals.current()
        return approvals is not None and approvals.store.get(req_id) is not None

    def _edit_refusal(self, d: msg.HITLDecision, requirement: Any) -> str:
        """Why ``d``'s edit may not run, or ``""``."""
        if not msg.HITLAction(d.action).is_confirm():
            return "an edit goes with `confirm`"
        if d.choice not in ("", msg.HITLChoice.ONCE.value):
            return "an edited call is approved `once`; no rule is saved for it"
        return EditableCall.refusal(
            requirement,
            d.edited_args or {},
            self._session.main_team,
            getattr(self._session, "permission_evaluator", None),
        )

    def _apply_edit(self, d: msg.HITLDecision, requirement: Any, agent: str) -> None:
        """Run ``requirement`` with ``d``'s edited arguments, and note the edit for the audit."""
        if d.edited_args is None or not msg.HITLAction(d.action).is_confirm():
            return
        execution = requirement.tool_execution
        original = dict(execution.tool_args or {})
        execution.tool_args = dict(d.edited_args)
        audit = getattr(self._session, "tool_audit", None)
        if audit is not None:
            audit.edited.record(str(execution.tool_name or ""), original, execution.tool_args)
        _HITL_LLM_LOGGER.info(
            "HITL %s: %s approved %s with edited arguments",
            d.requirement_id,
            agent,
            execution.tool_name,
        )

    async def resolve_batch(self, decisions: list[msg.HITLDecision]) -> AsyncIterator[msg.Message]:
        """Resolve every requirement from a multi-req pause in one shot.

        Agno's ``acontinue_run`` denies anything not in the
        resolved-requirements list.
        """
        if not decisions:
            return
        batch = await self._take_main_requirements(decisions)
        for error in batch.errors:
            yield error

        # Sub-agent approvals a previous backend left: once all of a
        # run's are answered, nothing in this process waits on them —
        # continue the sub-agent and the calls above it here.
        for ready in self._session.sub_agent_hitl.take_ready_restored():
            async for proto in ColdSpawnResume(self._session, self._stream_factory).resume(ready):
                yield proto

        if not batch.requirements:
            return  # everything was sub-agent or failed

        claimed = batch.run_id
        if claimed:
            self._continuing.add(claimed)
        try:
            refusal = self._flip_mode(decisions)
            if refusal is not None:
                yield refusal
            # Stop fires once the resumed run ends, with its reply
            # (``RunController.continue_run``) — not here, with none.
            async for proto in self._continue(batch):
                yield proto
        finally:
            if claimed:
                self._continuing.discard(claimed)

    async def resolve_single(
        self, requirement_id: str, action: str, choice: str = msg.HITLChoice.ONCE.value
    ) -> AsyncIterator[msg.Message]:
        """Resolve a single HITL requirement, through :meth:`resolve_batch`
        so the ``acontinue_run(requirements=...)`` call site exists once.

        ``action`` / ``choice`` are ``str`` as on the wire; producers can
        pass :class:`msg.HITLAction` / :class:`msg.HITLChoice` members.
        """
        decision = msg.HITLDecision(requirement_id=requirement_id, action=action, choice=choice)
        async for proto in self.resolve_batch([decision]):
            yield proto

    def waits_on(self, requirement_id: str) -> bool:
        """Whether the main agent's approval ``requirement_id`` waits for an answer here."""
        return self._store.entry(requirement_id) is not None

    def waits_in_run(self, requirement_id: str) -> bool:
        """Whether a live run here waits on ``requirement_id``: a sub-agent's question, or one call put to the person."""
        return self._session.sub_agent_hitl.waits_on(requirement_id)

    async def answer_in_run(self, requirement_id: str, action: msg.HITLAction) -> bool:
        """Answer the question a live run waits on where it waits; the run goes on itself. Whether it waited."""
        return bool(await self._session.sub_agent_hitl.resolve(requirement_id, action))

    def releasable(self) -> bool:
        """True when the permission mode now allows a main-agent approval that waits."""
        return any(
            self._allowed(req_id)
            for run_id in self._open_runs()
            for req_id in self._store.waiting_ids(run_id)
        )

    async def release_by_policy(self) -> AsyncIterator[msg.Message]:
        """Settle the main agent's waiting approvals the permission mode now allows.

        As :meth:`SubAgentHITLCoordinator.release_by_policy` does for sub-agents:
        a run whose every waiting approval is allowed is continued as the
        person's answer would continue it; in a run where some still need the
        person, the allowed ones wait, confirmed, for that answer. What the
        mode refuses or would still ask about stays.
        """
        for run_id in self._open_runs():
            waiting = self._store.waiting_ids(run_id)
            allowed = [req_id for req_id in waiting if self._allowed(req_id)]
            if not allowed:
                continue
            _HITL_LLM_LOGGER.info("Released %s by permission mode change (run %s)", allowed, run_id)
            for req_id in allowed:
                yield msg.RequirementResolved(requirement_id=req_id)
            if len(allowed) == len(waiting):
                decisions = [
                    msg.HITLDecision(requirement_id=req_id, action=msg.HITLAction.CONFIRM.value)
                    for req_id in allowed
                ]
                async for proto in self.resolve_batch(decisions):
                    yield proto
                continue
            for req_id in allowed:
                entry = await self._store.pop(req_id)
                if entry is not None:
                    entry.req.confirm()
                    await self._store.stash_auto_resolved(run_id, [entry.req])

    # ── Expiry (CORE-7) ──────────────────────────────────────────

    def expirable(self, now: float) -> bool:
        """Whether an approval waiting here has expired by ``now`` (Unix seconds) and nothing settles it yet."""
        return any(
            self._expired(req_id, now)
            for run_id in self._open_runs()
            for req_id in self._store.waiting_ids(run_id)
        ) or bool(self._session.sub_agent_hitl.expired_unawaited(now))

    async def expire_due(self, now: float) -> AsyncIterator[msg.Message]:
        """Decline every approval waiting here that expired by ``now``, as nobody's answer.

        As :meth:`release_by_policy` settles what a mode allows: every window
        is told each is resolved; a run whose every waiting approval expired
        is continued with them refused, the model reading that the request
        expired; in a run where some still wait on the person, the expired
        ones wait, refused, for that answer. A sub-agent's approval read back
        after a restart is refused the same way, and its run continued cold;
        one a sub-agent's run waits on in this process ends by its own wait
        (:meth:`SubAgentHITLCoordinator.wait_answered`).
        """
        for run_id in self._open_runs():
            refused: list[RunRequirement] = []
            for req_id in self._store.waiting_ids(run_id):
                if not self._expired(req_id, now):
                    continue
                entry = await self._store.pop(req_id)
                if entry is None:
                    continue
                entry.req.reject(note=expired_note(RequirementTool.of(entry.req).name))
                self._record_refusal(entry.req, expired=True)
                refused.append(entry.req)
                yield msg.RequirementResolved(requirement_id=req_id)
            if not refused:
                continue
            _HITL_LLM_LOGGER.info("Expired %d approval(s) of run %s", len(refused), run_id)
            if self._store.waiting_ids(run_id):
                await self._store.stash_auto_resolved(run_id, refused)
                continue
            batch = ResolvedBatch(
                run_id=run_id,
                requirements=list(refused),
                expired=[RequirementTool.of(req) for req in refused],
            )
            batch.requirements.extend(await self._store.drain_auto_resolved(run_id))
            self._continuing.add(run_id)
            try:
                async for proto in self._continue(batch):
                    yield proto
            finally:
                self._continuing.discard(run_id)
        sub_agents = self._session.sub_agent_hitl
        for req_id in sub_agents.expired_unawaited(now):
            if await sub_agents.resolve(req_id, msg.HITLAction.REJECT, expired=True):
                yield msg.RequirementResolved(requirement_id=req_id)
        for ready in sub_agents.take_ready_restored():
            async for proto in ColdSpawnResume(self._session, self._stream_factory).resume(ready):
                yield proto

    def _expired(self, req_id: str, now: float) -> bool:
        entry = self._store.entry(req_id)
        return (
            entry is not None
            and entry.request is not None
            and AskStamp.of_request(entry.request).expired(now)
        )

    def _open_runs(self) -> list[str]:
        """The runs with approvals waiting that no answer is continuing."""
        return [run_id for run_id in self._store.waiting_runs() if run_id not in self._continuing]

    def _allowed(self, req_id: str) -> bool:
        """Whether the permission mode now allows the waiting approval ``req_id``."""
        evaluator = getattr(self._session, "permission_evaluator", None)
        entry = self._store.entry(req_id)
        if evaluator is None or entry is None:
            return False
        if not getattr(entry.req, "needs_confirmation", False):
            return False
        tool = RequirementTool.of(entry.req)
        try:
            outcome = evaluator.evaluate_outcome(tool.name, dict(tool.args))
        except Exception:  # noqa: BLE001 — an unanswerable question stays with the person
            logger.warning("permission evaluation failed for %s", tool.name, exc_info=True)
            return False
        return outcome.decision is PermissionDecision.ALLOW

    def _record_refusal(self, req: RunRequirement, *, expired: bool = False) -> None:
        """Audit a paused call the person refused, or nobody answered before
        its request ``expired``, and fire ``PermissionDenied`` for it, and
        count it in the telemetry: it never runs, so no tool hook sees it
        (``core/utils/tool_audit.py``)."""
        tool = RequirementTool.of(req)
        OtelRuntime.note_refused(tool.name)
        self._notices.denied_later(
            tool.name,
            tool.args,
            PermissionNotices.BY_EXPIRY if expired else PermissionNotices.BY_PERSON,
        )
        audit = getattr(self._session, "tool_audit", None)
        if audit is None:
            return
        evaluator = getattr(self._session, "permission_evaluator", None)
        mode = getattr(getattr(evaluator, "mode", None), "value", None)
        audit.refused(
            agent=MAIN_AGENT_NAME,
            tool=tool.name,
            args=tool.args,
            decided_by=DecidedBy.EXPIRY if expired else DecidedBy.PERSON,
            mode=str(mode) if mode is not None else None,
        )

    async def _take_main_requirements(self, decisions: list[msg.HITLDecision]) -> ResolvedBatch:
        """Apply each decision the main team owns; route the rest to the
        sub-agent coordinator. Every applied requirement shares one run,
        and the run's auto-resolved requirements join them."""
        batch = ResolvedBatch()
        for d in decisions:
            # The wire carries the action as a plain string; the
            # coordinator reads it as the domain action it names.
            if await self._session.sub_agent_hitl.resolve(
                d.requirement_id, msg.HITLAction(d.action), edit=self._sub_agent_edit(d)
            ):
                # Sub-agent coordinator owns this req — drop any
                # main-team entry under the same id.
                await self._store.pop(d.requirement_id)
                continue
            entry = await self._store.pop(d.requirement_id)
            if entry is None:
                batch.errors.append(
                    msg.Error(
                        text=f"Unknown requirement: {d.requirement_id}",
                        code=msg.ErrorCode.UNKNOWN_REQUIREMENT.value,
                    )
                )
                continue
            if not batch.claim(entry.run_id):
                await self._store.register(
                    d.requirement_id, entry
                )  # back as it was, request and all
                batch.errors.append(
                    msg.Error(
                        text=(
                            f"Cross-run HITL batch rejected: "
                            f"requirement {d.requirement_id} belongs to run "
                            f"{entry.run_id} but batch is for run {batch.run_id}"
                        )
                    )
                )
                continue
            if d.edited_args is not None:
                self._apply_edit(d, entry.req, MAIN_AGENT_NAME)
            bound = self._binder.bind(d, entry)
            if bound.refusal:
                # Approved, but not this call: it is refused, not run.
                entry.req.reject(note=bound.refusal)
                batch.requirements.append(entry.req)
                batch.unbound.append(RequirementTool.of(entry.req))
                continue
            applied = _DECISION_APPLIER.apply(d, entry.req)
            if not applied.ok:
                batch.errors.append(msg.Error(text=applied.reason))
                continue
            self._binder.keep(bound)
            if not msg.HITLAction(d.action).is_confirm():
                self._record_refusal(entry.req)
            batch.requirements.append(entry.req)
            if d.action != msg.HITLAction.CONFIRM.value:
                batch.declined.append(RequirementTool.of(entry.req))
            persisted = self.permissions.persist_choice(d, entry.req)
            if not persisted.ok and persisted.reason:
                logger.debug(
                    "persist_choice: skipped for %s — %s", d.requirement_id, persisted.reason
                )
        if batch.run_id is not None:
            batch.requirements.extend(await self._store.drain_auto_resolved(batch.run_id))
        return batch

    def _sub_agent_edit(self, d: msg.HITLDecision) -> Callable[[Any], None] | None:
        """What the sub-agent coordinator calls on ``d``'s requirement before confirming it."""
        if d.edited_args is None:
            return None
        return lambda requirement: self._apply_edit(d, requirement, "sub-agent")

    def _flip_mode(self, decisions: list[msg.HITLDecision]) -> msg.Error | None:
        """Apply the batch's mode switch, if a decision carries one.

        Atomic — applied BEFORE ``acontinue_run`` resumes the agent, so
        the very next tool permission check sees the new mode. Closes the
        race where a separate ``/accept on`` fired alongside this batch
        was dispatched concurrently and lost: the agent resumed under the
        OLD mode and re-prompted for the next edit. The first non-empty
        value in the batch wins, so callers need not coordinate.

        A refusal (by the organisation's mode policy, most often) comes
        back as the ``msg.Error`` to show, in the words ``/accept`` would
        use; the approvals themselves still go through.
        """
        target = next(
            (d.set_permission_mode.strip() for d in decisions if d.set_permission_mode.strip()),
            "",
        )
        if not target:
            return None
        switch = self._session.mode.set_permission_mode(target)
        _HITL_LLM_LOGGER.info("resolve_hitl_batch: atomic mode flip → %s (%s)", target, switch.text)
        return msg.Error(text=switch.text) if switch.refused else None

    @staticmethod
    def _declined_cards(batch: ResolvedBatch) -> list[msg.Message]:
        """A started and a rejected-completed frame for each declined call.

        The window draws a tool card from ``tool_started`` and marks it "Not
        run" from ``tool_completed.is_rejected``. Agno's continuation streams
        neither for a rejected call, so the card appeared only after a
        reload, from the history. The result is the note the model is given.
        """
        cards: list[msg.Message] = []
        run_id = batch.run_id or ""
        refused = [(tool, declined_note(tool.name)) for tool in batch.declined]
        refused += [(tool, ActionBinding.blocked_note(tool.name)) for tool in batch.unbound]
        refused += [(tool, expired_note(tool.name)) for tool in batch.expired]
        for tool, note in refused:
            name = tool.name or "tool"
            cards.append(
                msg.ToolStarted(
                    tool_name=name,
                    friendly_name=_TOOL_FORMATTER.friendly_name(name),
                    args_summary=_TOOL_FORMATTER.args_summary(name, tool.args),
                    run_id=run_id,
                )
            )
            cards.append(
                msg.ToolCompleted(summary=note, full_result=note, run_id=run_id, is_rejected=True)
            )
        return cards

    async def _continue(self, batch: ResolvedBatch) -> AsyncIterator[msg.Message]:
        """Continue the paused run with the answered requirements."""
        run_id = batch.run_id
        _HITL_LLM_LOGGER.info(
            "resolve_hitl_batch: %d req(s) resolved, run_id=%s", len(batch.requirements), run_id
        )
        # Marked while it runs: a backend that dies before the run ends
        # leaves the mark, and the next one reports the run interrupted
        # rather than leave it paused with nothing to answer.
        if run_id:
            await self._store.begin_continuing(run_id)
        for proto in self._declined_cards(batch):
            yield proto
        try:
            async for proto in self._stream_factory(
                self._session.main_team.acontinue_run(
                    run_id=run_id,
                    session_id=self._session.session_id,
                    requirements=batch.requirements,
                    stream=True,
                    stream_events=True,
                )  # type: ignore[call-overload]  # kwargs + agno overload interplay
            ):
                yield proto
        finally:
            if run_id:
                await self._store.end_continuing(run_id)
                self._binder.forget_run(run_id)

    # ── Pause / stream lifecycle ────────────────────────────────

    async def handle_pause(self, event: PausedRun) -> PauseHandleResult:
        """Convert a paused team event into a typed
        :class:`PauseHandleResult`, through the controller's one
        :class:`PauseHandler` (the multiplexer shares it)."""
        return await self._pause_handler.handle(event)

    async def stream_with_subagent(
        self, team_stream: AsyncIterator[Any]
    ) -> AsyncIterator[msg.Message]:
        """Drive one team-stream lifecycle through a fresh
        :class:`HITLStreamMultiplexer`.

        The mux is instantiated per stream because its ``asyncio.Queue``
        + drain-task state is per-call — sharing would leak state across
        concurrent streams.
        """
        mux = HITLStreamMultiplexer(
            session=self._session,
            store=self._store,
            pause_handler=self._pause_handler,
            tracer=self._tracer,
        )
        pending: list[asyncio.Task[None]] = []
        try:
            async for proto in mux.stream(team_stream):
                if isinstance(proto, msg.ModelCompleted):
                    # A call that finished is counted as it finishes: a run
                    # that is killed before it ends never reports its own
                    # usage, and the tokens the call spent are then lost.
                    # The count is written beside the stream and not in it:
                    # a write in the stream would hold the frame back, and
                    # the window would hear of the call later than the
                    # model finished it.
                    pending.append(
                        BackgroundTasks.shared().start(
                            self._session.record_usage(
                                proto.run_id, proto.input_tokens, proto.output_tokens
                            ),
                            holder=f"usage:{proto.run_id}",
                            reason="a model call's token count",
                            name=f"usage-{proto.run_id}",
                        )
                    )
                yield proto
        finally:
            for task in pending:
                # Shielded: a cancelled run takes the stream down with
                # it, and the write of what its last call used has to
                # land all the same — the tokens were spent.
                with contextlib.suppress(Exception):
                    await asyncio.shield(task)

    async def sweep_run(self, run_id: str) -> None:
        """Drop pending + auto-resolved entries for a finished run."""
        await self._store.sweep_run(run_id)

    async def drop_waiting(self) -> list[str]:
        """The person cancelled the session's run: drop every approval it
        left waiting — the main agent's, the sub-agents' a previous backend
        left, and the questions its spawns and safety checks still wait on —
        so no later answer runs the call it asked about, no window attaching
        afterwards is offered it, and no later run's stream relays it.
        Returns the ids of the approvals dropped, for the windows to withdraw."""
        asked = self._waiting_ids()
        await self._store.drop_waiting()
        coordinator = self._session.sub_agent_hitl
        await coordinator.drop_restored()
        await coordinator.withdraw_live()
        left = set(self._waiting_ids())
        return [requirement_id for requirement_id in asked if requirement_id not in left]

    async def abandon_waiting(self) -> list[str]:
        """The person wrote again instead of answering: drop every approval, as
        :meth:`drop_waiting` does, and keep each paused run's turn in the history.

        Each waiting call gets the result a rejection in the dialog gives it
        (:func:`declined_note`), and the run counts as ended, so the next
        run reads the turn — its message and its work so far — before the
        new message. Agno leaves a paused run out of the history. Returns
        the ids of the approvals dropped, for the windows to withdraw.
        """
        runs = self._store.waiting_runs()
        dropped = await self.drop_waiting()
        db = self._session.main_team.db
        if db is None:
            return dropped
        history = RunHistory(db)
        role = getattr(self._session.main_team.model, "tool_message_role", "tool")
        for run_id in runs:
            try:
                await history.close_declined(
                    self._session.session_id, run_id, declined_note, tool_role=role
                )
            except Exception as exc:  # noqa: BLE001 — the new message still runs
                logger.warning("The abandoned run %s stays paused: %s", run_id, exc)
        return dropped

    def _waiting_ids(self) -> list[str]:
        """The ids of every approval still waiting on the person."""
        return [r.requirement_id for m in self.waiting_messages() for r in m.requirements]

    # ── What survives a reload or a restart ─────────────────────

    def waiting_messages(self) -> list[msg.RunPaused]:
        """Every approval of this session still waiting on the person,
        as the ``RunPaused`` a window shows a dialog for.

        Sent to a window when it attaches, so a dialog survives both a
        reload and a backend restart (the approvals are read back from
        the journal at start): the main agent's, then its sub-agents'.
        """
        return [
            *self._store.waiting_messages(),
            *self._session.sub_agent_hitl.waiting_requests(),
        ]

    async def resume_interrupted(self) -> AsyncIterator[msg.Message]:
        """Finish what a previous backend was continuing when it died.

        A main-agent run whose approvals had been answered left its
        ``continuing`` mark: the session is told it was interrupted, and
        Agno's stored run is closed rather than left paused. A sub-agent
        or team left its spawn link: it is reported failed to the call
        waiting on it, and that call's run goes on
        (``ColdSpawnResume.interrupted``). None is run again; each is
        taken once.
        """
        for run_id in await self._store.take_interrupted_runs():
            if await self._close_interrupted_run(run_id):
                yield msg.Info(text=self.INTERRUPTED_RUN)
        for link in self._session.sub_agent_hitl.take_interrupted():
            async for proto in ColdSpawnResume(self._session, self._stream_factory).interrupted(
                link
            ):
                yield proto

    async def _close_interrupted_run(self, run_id: str) -> bool:
        """Close Agno's stored run ``run_id``; ``True`` when it was found."""
        db = self._session.main_team.db
        if db is None:
            return False
        return await RunHistory(db).close_interrupted(
            self._session.session_id, run_id, self.INTERRUPTED_RUN
        )


__all__ = ["HitlController"]
