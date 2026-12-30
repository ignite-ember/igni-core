"""Bridge HITL approval between sub-agents and the user-facing TUI.

When the orchestrator's `spawn_agent` runs a specialist, the specialist's
tool calls run inside the parent agent's tool execution. Their
``RunPausedEvent``s never reach the backend's main run loop — Agno only
streams them out of the *current* `arun()` call, and the parent's tool
function eats them.

This coordinator gives them a path out: the sub-agent's stream handler
pushes the pending requirements here, the backend's main run loop polls
for them and forwards them to the FE as ordinary ``HITLRequest`` events,
and :meth:`HitlController.resolve_single` routes confirmation back into
the coordinator. The sub-agent's stream handler awaits the resolution,
then resumes the sub-agent via ``acontinue_run``.

Scope: per-Session. One instance lives on ``Session`` and is injected
into ``OrchestrateTools``. Threading: every shared field is touched only
from the asyncio event loop; no locks needed.

Durable when given an :class:`ApprovalJournal` (:meth:`attach_journal`;
the backend always does): each request is a row from the moment it is
pushed until it is answered. After a restart :meth:`restore` brings the
requests back with fresh events, so they are shown again and can be
answered. The ``spawn_agent`` call that was waiting on one died with the
backend, so nothing resumes on the answer — its parent run is surfaced
as interrupted, like any run a restart cut off — but the person is not
left with a question nobody can take.

The coordinator itself only orchestrates; each part of the flow lives
in its own module under :mod:`igni_core.core.hitl`:

* :attr:`pending` — the questions waiting for a person.
* :attr:`ledger` — the approvals' durable side (the journal).
* :attr:`turns` — the finished calls' results a continued turn needs.
* :attr:`relay` — who is relaying questions to a person right now.

The coordinator stays the one thing the rest of the code talks to:
every question, relay and turn is reached through its methods, and
each of them hands straight over to the part that owns the state.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Callable
from typing import Any, ClassVar

from agno.run.requirement import RunRequirement

from igni_core.core.activity.background import BackgroundTasks
from igni_core.core.approvals.approved_actions import ActionBinding
from igni_core.core.approvals.ask_stamp import AskStamp
from igni_core.core.approvals.declined import declined_note, expired_note
from igni_core.core.approvals.journal import ApprovalJournal
from igni_core.core.approvals.records import SpawnLink
from igni_core.core.config.permission_eval import PermissionDecision, PermissionEvaluator
from igni_core.core.hitl.ledger import ApprovalLedger
from igni_core.core.hitl.models import (
    DetailUpdate,
    HitlRequirement,
    PendingEntry,
    PendingHandle,
    PushedQuestion,
    RestoredRun,
)
from igni_core.core.hitl.question_wait import QuestionWait
from igni_core.core.hitl.registry import PendingRegistry
from igni_core.core.hitl.relay import RelayCounter
from igni_core.core.hitl.trace import HitlTrace
from igni_core.core.hitl.turns import TurnLedger
from igni_core.core.limits.turn_clock import TurnClock
from igni_core.core.sandbox_approvals.schemas import DEFAULT_ASK_TTL_SECONDS
from igni_core.core.tools.spawn_context import SpawnDeadline
from igni_core.core.utils.audit_schemas import SettledCall
from igni_core.core.utils.tool_audit import DecidedBy, ToolAudit
from igni_core.protocol import messages as msg

#: Where the coordinator's own pushes are recorded, whatever the layer
#: keeps in its logs.
_LLM_LOGGER = logging.getLogger("igni_core.llm_calls")
logger = logging.getLogger(__name__)


class SubAgentHITLCoordinator:
    """Per-session registry of sub-agent HITL requirements.

    See the module docstring for the full flow.
    """

    #: How often a question's wait looks again whether anybody is there to answer.
    ATTENDANCE_POLL_SECONDS: ClassVar[float] = 1.0

    def __init__(self, audit: ToolAudit | None = None) -> None:
        #: Where a sub-agent's paused call the person refuses is recorded:
        #: it never runs, so no tool hook sees it.
        self.audit = audit
        self.pending = PendingRegistry()
        self.turns = TurnLedger()
        self.ledger = ApprovalLedger(self.turns)
        self.relay = RelayCounter()
        self._trace = HitlTrace()
        self._evaluator_ref: Callable[[], PermissionEvaluator | None] = lambda: None
        #: Whether a person is connected to answer now; unset, somebody always is.
        self._attended: Callable[[], bool] = lambda: True
        #: Nobody will ever answer here (a headless ``igni -m``).
        self._unattended = False
        #: The tools of sub-agent pauses nobody could be asked about.
        self._unanswered: list[str] = []

    # ── Nobody to ask ──────────────────────────────────────────────

    def mark_unattended(self) -> None:
        """Nobody will answer a question in this process: a headless run.

        A sub-agent that pauses then ends its run at the pause instead of
        waiting for an answer that never comes (campaign R092, R128: the
        headless run hung until killed), and the run reports it.
        """
        self._unattended = True

    @property
    def unattended(self) -> bool:
        """Whether nobody will answer a question in this process."""
        return self._unattended

    def record_unanswered(self, tool_names: list[str]) -> None:
        """A sub-agent paused on these tools and nobody could be asked; each named once."""
        self._unanswered.extend(n for n in tool_names if n not in self._unanswered)

    def take_unanswered(self) -> list[str]:
        """The tools recorded by :meth:`record_unanswered`, once."""
        taken, self._unanswered = self._unanswered, []
        return taken

    # ── The policy ─────────────────────────────────────────────────

    def use_policy(self, evaluator_ref: Callable[[], PermissionEvaluator | None]) -> None:
        """Settle a sub-agent's pause from the session's permission policy first.

        Agno pauses a sub-agent's call to a tool built with
        ``requires_confirmation`` before any policy has seen it, exactly as
        it pauses the main agent's. The main agent's pauses are answered
        from the evaluator (``backend/pause_handler.py``, the headless
        ``PausePolicyResolver``); a sub-agent's went straight to a person,
        so under ``--read-only`` or plan mode an ``ls`` was asked about
        instead of run, a command read-only refuses was asked about
        instead of refused, and an allow rule was not honoured (campaign
        R092, R106, R128, R188, R741).
        """
        self._evaluator_ref = evaluator_ref

    def settle_by_policy(self, requirements: list[Any]) -> list[Any]:
        """Confirm or reject what the policy decides; return the rest.

        Applied as the main agent's pauses are: ALLOW confirms, DENY
        rejects with its reason, anything else is left for a person.
        Nothing is allowed here that the evaluator did not allow.
        """
        evaluator = self._evaluator_ref()
        if evaluator is None:
            return list(requirements)
        undecided: list[Any] = []
        for requirement in requirements:
            execution = getattr(requirement, "tool_execution", None)
            if execution is None or not getattr(requirement, "needs_confirmation", False):
                undecided.append(requirement)
                continue
            name = str(execution.tool_name or "")
            try:
                outcome = evaluator.evaluate_outcome(name, dict(execution.tool_args or {}))
            except Exception:  # noqa: BLE001 — an unanswerable pause goes to a person
                logging.getLogger(__name__).warning(
                    "permission evaluation failed for %s", name, exc_info=True
                )
                undecided.append(requirement)
                continue
            if outcome.decision is PermissionDecision.ALLOW:
                requirement.confirm()
                self._record_settled(evaluator, name, execution.tool_args, outcome.source)
                _LLM_LOGGER.info("Auto-confirmed %s by permission policy (sub-agent)", name)
            elif outcome.decision is PermissionDecision.DENY:
                requirement.reject(note=f"Blocked: {outcome.reason}")
                _LLM_LOGGER.info("Auto-rejected %s (%s) (sub-agent)", name, outcome.reason)
            else:
                undecided.append(requirement)
        return undecided

    def release_by_policy(self) -> list[str]:
        """Release every waiting question the policy now allows; return their ids.

        Called when the permission mode changes: a switch to Auto lets the
        calls already waiting run, exactly as an answer would. A question
        the policy refuses or would still ask about stays for the person —
        a mode change only releases. A single-call safety question is the
        person's alone and is never released here.
        """
        evaluator = self._evaluator_ref()
        if evaluator is None:
            return []
        released: list[str] = []
        for requirement_id in self.pending.ids():
            entry = self.pending.entry(requirement_id)
            if entry is None or entry.event.is_set():
                continue
            requirement = entry.requirement
            if not isinstance(requirement, RunRequirement) or not requirement.needs_confirmation:
                continue
            name, args = entry.tool_name, entry.tool_args
            try:
                outcome = evaluator.evaluate_outcome(name, args)
            except Exception:  # noqa: BLE001 — an unanswerable question stays with the person
                logging.getLogger(__name__).warning(
                    "permission evaluation failed for %s", name, exc_info=True
                )
                continue
            if outcome.decision is not PermissionDecision.ALLOW:
                continue
            requirement.confirm()
            self._record_settled(evaluator, name, args, outcome.source)
            entry.event.set()
            BackgroundTasks.shared().start_if_running(
                self.ledger.forget(requirement_id), holder="sub-agent-question"
            )
            _LLM_LOGGER.info("Released %s by permission mode change (sub-agent)", name)
            released.append(requirement_id)
        return released

    def _record_settled(
        self, evaluator: PermissionEvaluator, name: str, args: Any, source: str
    ) -> None:
        """Note a call the policy confirmed, so its audit entry names the policy, not a person."""
        if self.audit is None:
            return
        mode = getattr(getattr(evaluator, "mode", None), "value", None)
        self.audit.settled.record(
            name,
            args,
            SettledCall(source=str(source), mode=str(mode) if mode is not None else None),
        )

    @property
    def new_arrival(self) -> asyncio.Event:
        """Set when something the frontend has not seen arrives — a new
        question, or a better explanation for one it has."""
        return self.pending.new_arrival

    # ── Durability ────────────────────────────────────────────────

    def attach_journal(self, journal: ApprovalJournal, session_id: Callable[[], str]) -> None:
        """Write requests through to ``journal`` from now on."""
        self.ledger.attach(journal, session_id)

    def restore(self, session_id: str) -> int:
        """Bring back what ``session_id`` left waiting; returns how many."""
        restored = self.ledger.restore(session_id)
        for stored in restored:
            if stored.request is not None and stored.request.details:
                stored.requirement.details = stored.request.details  # type: ignore[attr-defined]
            # Already "surfaced": it reaches a window by
            # :meth:`waiting_requests`, when one attaches.
            self.pending.add(
                stored.requirement_id,
                PendingEntry(
                    requirement=stored.requirement,
                    run_id=stored.run_id,
                    agent_path=stored.agent_path,
                    surfaced=True,
                    # As it was raised: a pack that changed since does not move it.
                    stamp=AskStamp.of_request(stored.request) if stored.request else None,
                ),
            )
            self.pending.mark_restored(stored.requirement_id)
        return len(restored)

    def take_ready_restored(self) -> list[RestoredRun]:
        """Restored runs every one of whose approvals is now answered.

        Each is returned once, with its requirements as decided and the
        link the journal kept, for :class:`ColdSpawnResume` to continue.
        """
        ready = self.pending.take_ready()
        for run in ready:
            link = self.ledger.spawn_link(run.run_id)
            if link is not None:
                run.link = link
        return ready

    def take_interrupted(self) -> list[SpawnLink]:
        """Links whose answered run was still being continued when the
        previous backend died — each returned once."""
        return self.ledger.take_interrupted()

    async def forget_spawn(self, run_id: str) -> None:
        """The run is over: its spawn link is of no use to anybody."""
        await self.ledger.forget_spawn(run_id)

    async def drop_restored(self) -> int:
        """The person cancelled the session's run: drop the approvals a
        previous backend left, so answering one continues nothing.

        Their rows and spawn links leave the journal, so a restart does
        not ask again. A question a running spawn waits on is not
        dropped here: cancelling the run stops the spawn, and the spawn
        drops its own questions (``cleanup``). Returns how many went.
        """
        dropped = self.pending.drop_restored()
        for handle in dropped:
            await self.ledger.forget(handle.requirement_id)
        for run_id in {handle.entry.run_id for handle in dropped}:
            await self.ledger.forget_spawn(run_id)
        return len(dropped)

    async def withdraw_live(self) -> list[str]:
        """The person cancelled the session's run: refuse every question it
        still waits on, and return their ids.

        Cancelling the run stops the spawn or safety check that asked, and
        it drops its own question as it unwinds (:meth:`cleanup`). Until it
        has, the question stayed open: a run started meanwhile relayed it
        as its own approval, and answering it once its asker was gone said
        "Unknown requirement". Refused here, at the cancel, it is shown to
        nobody again and runs nothing, however long the unwinding takes.
        """
        withdrawn = self.pending.withdraw_live()
        for handle in withdrawn:
            execution = getattr(handle.entry.requirement, "tool_execution", None)
            handle.entry.requirement.reject(
                note=declined_note(str(getattr(execution, "tool_name", "") or ""))
            )
            handle.entry.event.set()
            await self.ledger.forget(handle.requirement_id)
        return [handle.requirement_id for handle in withdrawn]

    # ── Questions ─────────────────────────────────────────────────

    def waiting_requests(self) -> list[msg.RunPaused]:
        """One ``RunPaused`` per sub-agent run with requests not yet
        answered — what a window attaching to the session is shown."""
        return self.pending.waiting_requests()

    @property
    def waiting_count(self) -> int:
        """Sub-agent runs blocked on a person right now — each one's
        spawn is doing nothing but wait."""
        return self.pending.waiting_count

    def has_unresolved(self) -> bool:
        """Whether any question is still unanswered."""
        return self.pending.has_unresolved

    def request_for(self, req_id: str) -> msg.HITLRequest | None:
        """The request a window is shown for ``req_id``."""
        return self.pending.request_for(req_id)

    def list_new_pending(self) -> list[PendingHandle]:
        """The questions not yet surfaced to the frontend; mark them shown.

        Called by the backend run loop. Idempotent across calls — once a
        question is surfaced it will not be returned again.
        """
        return self.pending.take_unsurfaced()

    def take_detail_updates(self) -> list[DetailUpdate]:
        """The explanations for still-open questions; each returned once."""
        return self.pending.take_updates()

    def hand_back(self, entries: list[PendingHandle]) -> None:
        """Return taken-but-unshown questions for the next relay to surface."""
        self.pending.hand_back(entries)

    async def push_requirement(
        self,
        req: RunRequirement | HitlRequirement,
        run_id: str,
        agent_path: list[str] | None = None,
        session_id: str = "",
    ) -> str:
        """Called from the sub-agent stream handler when its run pauses.

        ``session_id`` is the sub-agent run's own Agno session: with the
        calls waiting above it (:class:`SpawnCalls`) it is what a backend
        that starts cold needs to continue the run.
        """
        (requirement_id,) = await self.push_requirements(
            [PushedQuestion(requirement=req, agent_path=list(agent_path or []))],
            run_id=run_id,
            session_id=session_id,
        )
        return requirement_id

    async def push_requirements(
        self, questions: list[PushedQuestion], run_id: str, session_id: str = ""
    ) -> list[str]:
        """Every question of one pause, shown to the person as one request.

        All are added together and the frontend is woken once, so a pause
        of six questions is one ``RunPaused``, not one per question.
        """
        entries = [
            (
                str(uuid.uuid4())[:8],
                PendingEntry(requirement=q.requirement, run_id=run_id, agent_path=q.agent_path),
            )
            for q in questions
        ]
        paths = [entry.agent_path for _, entry in entries]
        _LLM_LOGGER.info(
            "coord.push_requirements: id_self=%s run_id=%s paths=%s", id(self), run_id, paths
        )
        self._trace.record(
            f"coord.push_requirements: coord_id={id(self)} run_id={run_id} paths={paths}"
        )
        # All added at once, with no await between: whoever takes the
        # waiting questions takes the whole pause.
        for requirement_id, entry in entries:
            self.pending.add(requirement_id, entry)
        recording = BackgroundTasks.shared().start(
            self._record_all(entries, session_id), holder="sub-agent-question"
        )
        try:
            await asyncio.shield(recording)
        except BaseException:
            # Cancelled mid-write: the caller never gets the ids, so it
            # cannot drop the questions — they are dropped here, or a
            # restart asks them again.
            await self._withdraw([rid for rid, _ in entries], recording)
            raise
        self.pending.new_arrival.set()
        return [requirement_id for requirement_id, _ in entries]

    async def _record_all(self, entries: list[tuple[str, PendingEntry]], session_id: str) -> None:
        """Write a pause's questions and their spawn links to the journal."""
        for requirement_id, entry in entries:
            await self.ledger.record(requirement_id, entry)
            await self.ledger.record_spawn(entry.run_id, session_id, entry.agent_path)

    async def _withdraw(self, requirement_ids: list[str], recording: asyncio.Future[None]) -> None:
        """Drop questions whose push did not finish, once their rows have landed."""
        for requirement_id in requirement_ids:
            self.pending.remove(requirement_id)
        await asyncio.wait({recording})
        for requirement_id in requirement_ids:
            await self.ledger.forget(requirement_id)

    async def update_details(self, req_id: str, details: str) -> None:
        """Set why a pending question is being asked, on screen too.

        Not yet surfaced: it goes out with the new text. Already
        surfaced: queued for the relay to send as an update. Answered or
        gone: nothing to do.
        """
        entry = self.pending.entry(req_id)
        if entry is None or entry.event.is_set():
            return
        entry.explain(details)
        await self.ledger.update_request(req_id, entry.request(req_id))
        if entry.surfaced:
            self.pending.queue_update(DetailUpdate(requirement_id=req_id, details=details))
            self.pending.new_arrival.set()

    async def resolve(
        self,
        req_id: str,
        action: msg.HITLAction | str,
        edit: Callable[[Any], None] | None = None,
        *,
        expired: bool = False,
    ) -> bool:
        """Called from :meth:`HitlController.resolve_batch`. Returns
        True if handled here.

        ``edit``, for a confirmed call the person edited, puts their
        arguments into the requirement before it is confirmed.
        ``expired``, with ``reject``: nobody answered before the question
        expired (CORE-7), and the model and the audit say so.

        ``action`` is the person's decision — ``confirm`` or ``reject``.
        It travels on the wire as a plain string, so it is read as
        :class:`msg.HITLAction` here: a member stays itself, and any
        other string becomes the action it names (``unknown`` for a
        string that names none).
        """
        entry = self.pending.entry(req_id)
        if entry is None or entry.event.is_set():
            # Gone, or settled already — answered, or refused by a cancel
            # while its asker unwinds: an answer now changes nothing.
            return False
        if msg.HITLAction(action).is_confirm():
            if edit is not None:
                edit(entry.requirement)
            unbound = self._unbound(entry, edited=edit is not None)
            if unbound:
                # Approved, but not this call: it is refused, not run.
                entry.requirement.reject(note=unbound)
                self._record_refusal(entry, DecidedBy.APPROVAL_BINDING, ActionBinding.REASON)
            else:
                entry.requirement.confirm()
        else:
            tool_execution = getattr(entry.requirement, "tool_execution", None)
            tool_name = str(getattr(tool_execution, "tool_name", "") or "")
            if expired:
                entry.requirement.reject(note=expired_note(tool_name))
                self._record_refusal(entry, DecidedBy.EXPIRY)
            else:
                entry.requirement.reject(note=declined_note(tool_name))
                self._record_refusal(entry)
        entry.event.set()
        # Answered: a restart from here on must not ask again. A
        # restored request stays until its run is continued
        # (:meth:`take_ready_restored`): nothing in this process waits
        # on it.
        await self.ledger.forget(req_id)
        return True

    @staticmethod
    def _unbound(entry: PendingEntry, *, edited: bool) -> str:
        """The refusal when the call ``entry`` would run is not the one the person approved; ``""`` when it is.

        Approved as asked, the call must still be the one the question named
        — it may have waited in a journal row a restart read it back from.
        Edited, the approved call is the person's own, which the requirement
        holds now and runs as it is: a sub-agent's calls do not pass the main
        agent's tool hook, so nothing rewrites them after this.
        """
        if edited:
            return ""
        binding = ActionBinding.approved(entry.tool_name, entry.raised_with.action_digest)
        return binding.refusal(entry.tool_name, entry.tool_args) if binding is not None else ""

    def _record_refusal(
        self,
        entry: PendingEntry,
        decided_by: DecidedBy = DecidedBy.PERSON,
        reason: str | None = None,
    ) -> None:
        """Audit a sub-agent's paused call that was refused (by the person, by default).

        Only an Agno requirement — a sub-agent's own call. A single-call
        question (:class:`HitlRequirement`) is asked from inside the main
        agent's permission pipeline, which records the refusal itself.
        """
        if self.audit is None or not isinstance(entry.requirement, RunRequirement):
            return
        execution = entry.requirement.tool_execution
        self.audit.refused(
            agent=entry.agent_path[-1] if entry.agent_path else "sub-agent",
            tool=str(execution.tool_name or "") if execution is not None else "",
            args=(execution.tool_args or {}) if execution is not None else {},
            decided_by=decided_by,
            reason=reason,
        )

    def attend_by(self, attended: Callable[[], bool]) -> None:
        """Read whether a person is connected to answer from ``attended``."""
        self._attended = attended

    def question_wait(self) -> float | None:
        """How long a question pushed now waits: ``0`` not at all, ``None`` until it is answered."""
        evaluator = self._evaluator_ref()
        mode = evaluator.mode if evaluator is not None else None
        return QuestionWait.seconds(mode, attended=self._attended())

    @property
    def nobody_to_ask(self) -> bool:
        """An unattended session with nobody connected: a question is refused, not asked."""
        return self.question_wait() == 0

    async def wait_answered(self, req_ids: list[str], *, remote: bool = False) -> bool:
        """Wait for every one of ``req_ids``; ``False`` when the bound passed or nobody is there any more.

        The bound is the policy's wait, and the soonest any of the questions
        expires (CORE-7), read against the wall clock so a VM that was
        suspended meanwhile ends the wait as soon as it is back.

        ``remote``: the questions were sent to the person's phone because
        nobody here could answer (CORE-8). Nobody here is what they wait
        through, so only their expiry ends the wait.
        """
        loop = asyncio.get_running_loop()
        wait = None if remote else self.question_wait()
        deadline = None if wait is None else loop.time() + wait
        expires_at = self._soonest_expiry(req_ids)
        if remote and expires_at is None:
            # As long as DocChain is told it waits (``ASK_LIFETIME_SECONDS``).
            expires_at = int(time.time()) + DEFAULT_ASK_TTL_SECONDS
        # Not busy: a question waiting on a person keeps nothing awake.
        answered = BackgroundTasks.shared().daemon(self._every_one(req_ids), name="approval-wait")
        try:
            while True:
                look = self.ATTENDANCE_POLL_SECONDS
                if deadline is not None:
                    look = min(look, deadline - loop.time())
                if expires_at is not None:
                    look = min(look, expires_at - time.time())
                done, _ = await asyncio.wait({answered}, timeout=max(0.0, look))
                if done:
                    answered.result()
                    return True
                if deadline is not None and loop.time() >= deadline:
                    return False
                if not remote and self.nobody_to_ask:
                    return False
                if expires_at is not None and time.time() >= expires_at:
                    logger.info("approval request(s) %s expired before anyone answered", req_ids)
                    return False
        finally:
            answered.cancel()

    def waits_on(self, req_id: str) -> bool:
        """Whether a run in this process waits on the question ``req_id``, still unanswered."""
        return self.pending.waits_live(req_id)

    @property
    def session_id(self) -> str:
        """The session whose questions these are; ``""`` when none is attached."""
        return self.ledger.session_id()

    def _soonest_expiry(self, req_ids: list[str]) -> int | None:
        """When the first of ``req_ids`` expires, in Unix seconds; none when none does."""
        expiries = [
            entry.raised_with.expires_at
            for req_id in req_ids
            if (entry := self.pending.entry(req_id)) is not None
            and entry.raised_with.expires_at is not None
        ]
        return min(expiries) if expiries else None

    def expired_unawaited(self, now: float) -> list[str]:
        """The questions read back after a restart that expired by ``now``: nothing here waits on them to end."""
        return [
            req_id
            for req_id in self.pending.restored_ids()
            if (entry := self.pending.entry(req_id)) is not None and entry.raised_with.expired(now)
        ]

    async def _every_one(self, req_ids: list[str]) -> None:
        for req_id in req_ids:
            await self.wait_resolved(req_id)

    async def wait_resolved(self, req_id: str) -> RunRequirement | HitlRequirement:
        """Called from the sub-agent stream handler. Blocks until user resolves."""
        entry = self.pending.entry(req_id)
        if entry is None:
            raise KeyError(req_id)
        self.pending.mark_awaited(req_id, True)
        try:
            # However long the person takes: only the question's own expiry,
            # which :meth:`wait_answered` and the backend's expiry loop keep, ends it.
            with SpawnDeadline.waiting_on_person(), TurnClock.waiting_on_person():
                await entry.event.wait()
        finally:
            self.pending.mark_awaited(req_id, False)
        return entry.requirement

    async def cleanup(self, req_id: str) -> None:
        """Drop the entry once spawn_agent has resumed past it."""
        entry = self.pending.remove(req_id)
        if entry is not None and not entry.event.is_set():
            SpawnDeadline.note_unanswered()
        # The spawn link stays until the run's stream ends: a restart
        # while the answered run is still being continued must find it
        # (:meth:`take_interrupted`).
        await self.ledger.forget(req_id)

    # ── Relays ────────────────────────────────────────────────────

    def open_relay(self) -> None:
        """A forwarder starts relaying questions to a person."""
        self.relay.open()

    def close_relay(self) -> None:
        """A forwarder opened with :meth:`open_relay` has stopped."""
        self.relay.close()

    @property
    def has_relay(self) -> bool:
        """Whether a requirement pushed now would reach a person."""
        return self.relay.has_relay

    # ── Turns ──────────────────────────────────────────────────────

    async def tool_finished(self, run_id: str, tool_call_id: str, result: str) -> None:
        """A call of ``run_id`` finished (``core/hooks/turn_results.py``).

        Kept for the turn a spawn of that run may be waiting in; written
        to the journal once a spawn of the run waits on a person, so a
        restart can continue the turn with every call's result.
        """
        await self.turns.tool_finished(run_id, tool_call_id, result)

    def turn_results(self, run_id: str) -> dict[str, str]:
        """The stored results of ``run_id``'s finished calls."""
        return self.turns.results(run_id)

    async def forget_turn(self, run_id: str) -> None:
        """``run_id`` is over: its results are of no use to anybody."""
        await self.turns.forget(run_id)


__all__ = ["SubAgentHITLCoordinator"]
