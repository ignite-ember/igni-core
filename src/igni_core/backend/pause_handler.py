"""Turn Agno RunPausedEvents into protocol messages + auto-decisions.

Extracted from :mod:`igni_core.backend.server_pause` — the previous
free function ``handle_pause`` was 77 LoC of procedural logic
reaching into ``backend._session.permission_evaluator`` and
``backend._pending_requirements``. This class takes both as
constructor args so the reach-back is gone and the state seams are
explicit.

The ``_apply_auto_decision`` free helper had a string-dispatch
smell (``if decision == "confirm": ... else: ...``) that the audit
flagged as offender #7. It's replaced here by two private methods
(:meth:`_auto_confirm` / :meth:`_auto_reject`), selected
polymorphically off the :class:`AutoDecision` enum inside
:meth:`handle`.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from igni_core.backend.pending_requirements_store import PendingRequirementsStore
from igni_core.backend.schemas_pause import (
    ApplyDecisionResult,
    AutoDecision,
    PauseHandleResult,
    PendingRequirement,
)
from igni_core.core.approvals.ask_stamp import AskStamp
from igni_core.core.approvals.remote import RemoteApproval
from igni_core.core.config.permission_eval import PermissionDecision
from igni_core.core.hitl.editable_call import EditableCall
from igni_core.core.hooks.bypass_guard import BypassGuard
from igni_core.core.hooks.bypass_tool_kind import ToolKind
from igni_core.core.hooks.permission_notices import PermissionNotices
from igni_core.core.paths import MAIN_AGENT_NAME
from igni_core.core.tools.orchestrate_symbols import NO_BRIDGE
from igni_core.core.utils.tool_audit import DecidedBy, ToolAudit
from igni_core.protocol import messages as msg
from igni_core.protocol.tool_friendly_names import ToolFriendlyNames

logger = logging.getLogger(__name__)


class PauseHandler:
    """Convert a RunPausedEvent into FE messages + auto-resolutions.

    Why do this at all: Agno's ``requires_confirmation`` gate pauses
    every "ask"-level tool indiscriminately. Without this pre-step,
    plan-mode-deny, acceptEdits-allow, bypass-allow, and matching
    ``deny:`` rules could never short-circuit the dialog — the user
    would see an approval prompt for tools the policy already decided
    about.
    """

    def __init__(
        self,
        evaluator: Any | None,
        store: PendingRequirementsStore,
        audit: ToolAudit | None = None,
        notices: PermissionNotices | None = None,
        nobody_to_ask: Callable[[], bool] = lambda: False,
        remote: Callable[[], Awaitable[bool]] = RemoteApproval.available,
    ) -> None:
        """Bind the evaluator + store the handler operates on.

        ``evaluator`` may be ``None`` (defensive — some test
        fixtures wire a session without a ``permission_evaluator``);
        in that case every req falls through to the user prompt.
        ``audit`` records the calls the policy refuses here: they
        never run, so no tool hook sees them. ``nobody_to_ask`` says the
        session is unattended and nobody is connected to answer now;
        ``remote`` whether such a pause waits for the person's phone
        instead (CORE-8), where the ask is published as every ask is.
        """
        self._evaluator = evaluator
        self._store = store
        self._audit = audit
        #: ``PermissionRequest`` for what is put to the person,
        #: ``PermissionDenied`` for what the policy refuses here.
        self._notices = notices
        self._nobody_to_ask = nobody_to_ask
        self._remote = remote

    async def handle(self, event: Any) -> PauseHandleResult:
        """Route each requirement through the evaluator, deferring
        only what the policy left undecided.

        Returns:
        * ``messages`` — what to forward to the FE. Either a single
          ``RunPaused`` (when at least one req still needs the user)
          or empty (when the evaluator decided every req).
        * ``auto_resolved`` — Agno requirement objects the evaluator
          already confirmed or rejected. Caller resumes Agno with
          these via ``acontinue_run`` (all-auto case) or stashes them
          on the store's auto-resolved bucket for the eventual
          ``resolve_hitl_batch`` (mixed case).
        * ``run_id`` — the paused run; needed by the resume.
        """
        run_id_raw = getattr(event, "run_id", None)
        run_id = str(run_id_raw) if run_id_raw else None
        requirements: list[msg.HITLRequest] = []
        auto_resolved: list[Any] = []
        #: Read once a pause needs it: whether it waits for the phone.
        for_the_phone: bool | None = None

        for req in getattr(event, "active_requirements", []) or []:
            req_id = str(uuid.uuid4())[:8]
            tool_exec = getattr(req, "tool_execution", None)
            raw_name = str(getattr(tool_exec, "tool_name", "") if tool_exec else "")
            tool_args = dict(getattr(tool_exec, "tool_args", {}) if tool_exec else {})

            classified = self._classify(raw_name, tool_args)

            if classified is not None:
                auto_decision, reason, source = classified
                result = self._apply(req, auto_decision, raw_name, run_id, reason)
                if result.ok:
                    if auto_decision is AutoDecision.REJECT:
                        self._refused(raw_name, tool_args, reason, source)
                    auto_resolved.append(req)
                    continue
                # Fall through to the user-prompt path on any
                # ``req.confirm() / req.reject()`` failure.

            if self._nobody_to_ask():
                # An unattended session nobody is connected to: nothing waits
                # on a person not there, unless their phone can answer.
                if for_the_phone is None:
                    for_the_phone = await self._remote()
                if not for_the_phone:
                    note = self._unasked_note(raw_name, tool_args)
                    if self._auto_reject(req, raw_name, run_id, note, note=note).ok:
                        self._refused(raw_name, tool_args, note, "mode")
                        auto_resolved.append(req)
                        continue

            # Defer: ask the user. The stamp is read now, once: the ask
            # keeps the tier and the call it was raised with.
            request = AskStamp.raise_for(raw_name, tool_args).on(
                msg.HITLRequest(
                    requirement_id=req_id,
                    tool_name=raw_name,
                    friendly_name=ToolFriendlyNames.friendly_name(raw_name),
                    tool_args=tool_args,
                    editable=EditableCall.editable(req),
                )
            )
            await self._store.register(
                req_id, PendingRequirement(req=req, run_id=run_id, request=request)
            )
            requirements.append(request)
            if self._notices is not None:
                self._notices.requested_later(raw_name, tool_args)

        messages: list[msg.Message] = []
        if requirements:
            messages.append(msg.RunPaused(run_id=run_id or "", requirements=requirements))
        return PauseHandleResult(
            messages=messages,
            auto_resolved=auto_resolved,
            run_id=run_id,
        )

    # ── Private helpers ─────────────────────────────────────────────

    def _classify(
        self, raw_name: str, tool_args: dict[str, Any]
    ) -> tuple[AutoDecision, str, str] | None:
        """Ask the evaluator for its verdict and translate to the enum.

        Returns ``None`` on DEFER, on evaluator absence, or on any
        evaluator exception — all three collapse to the user-prompt
        path. On DENY/ALLOW returns ``(AutoDecision, reason, source)``: the
        reason string comes from the evaluator outcome in the same
        pass so it can't drift from the decision (the two-scan drift
        the audit flagged when this used to call ``evaluate`` and
        ``explain_deny`` separately).
        """
        if self._evaluator is None:
            return None
        try:
            outcome = self._evaluator.evaluate_outcome(raw_name, tool_args)
        except Exception as exc:
            logger.warning(
                "permission_evaluator.evaluate(%s) raised %s — falling back to user prompt",
                raw_name,
                exc,
            )
            return None
        if outcome.decision is PermissionDecision.DENY:
            return AutoDecision.REJECT, outcome.reason, outcome.source
        if outcome.decision is PermissionDecision.ALLOW:
            return AutoDecision.CONFIRM, "", outcome.source
        return None

    @staticmethod
    def _unasked_note(raw_name: str, tool_args: dict[str, Any]) -> str:
        """The guard's refusal when one of its rules names the danger, else the sub-agent's outcome."""
        kind = ToolKind.of(raw_name)
        danger = kind.rule(tool_args, None) or kind.secret_read(tool_args)
        return BypassGuard.nobody_to_approve(danger) if danger else NO_BRIDGE

    def _refused(self, raw_name: str, tool_args: dict[str, Any], reason: str, source: str) -> None:
        """Audit a paused call refused here, and fire ``PermissionDenied`` for it."""
        self._record_refusal(raw_name, tool_args, reason, source)
        if self._notices is not None:
            self._notices.denied_later(raw_name, tool_args, PermissionNotices.BY_EVALUATOR)

    def _record_refusal(
        self, raw_name: str, tool_args: dict[str, Any], reason: str, source: str
    ) -> None:
        """Audit a paused call the policy refused (``core/utils/tool_audit.py``)."""
        if self._audit is None:
            return
        mode = getattr(getattr(self._evaluator, "mode", None), "value", None)
        self._audit.refused(
            agent=MAIN_AGENT_NAME,
            tool=raw_name,
            args=tool_args,
            decided_by=DecidedBy.of_policy(source),
            mode=str(mode) if mode is not None else None,
            reason=reason,
        )

    def _apply(
        self,
        req: Any,
        decision: AutoDecision,
        raw_name: str,
        run_id: str | None,
        reason: str,
    ) -> ApplyDecisionResult:
        """Polymorphic dispatch on the enum. Kept as a two-line
        method so a future third variant is a one-branch add."""
        if decision is AutoDecision.CONFIRM:
            return self._auto_confirm(req, raw_name, run_id)
        return self._auto_reject(req, raw_name, run_id, reason)

    def _auto_confirm(self, req: Any, raw_name: str, run_id: str | None) -> ApplyDecisionResult:
        """Confirm a requirement on the caller's behalf."""
        try:
            req.confirm()
        except Exception as exc:
            logger.warning(
                "auto-confirm raised for %s: %s — falling back to user prompt",
                raw_name,
                exc,
            )
            return ApplyDecisionResult(ok=False, reason=str(exc))
        logger.info("Auto-confirmed %s by permission policy (run_id=%s)", raw_name, run_id)
        return ApplyDecisionResult(ok=True)

    def _auto_reject(
        self, req: Any, raw_name: str, run_id: str | None, reason: str, note: str | None = None
    ) -> ApplyDecisionResult:
        """Reject a requirement on the caller's behalf; the model reads ``note``, by default the reason."""
        try:
            req.reject(note=note if note is not None else f"Blocked: {reason}")
        except Exception as exc:
            logger.warning(
                "auto-reject raised for %s: %s — falling back to user prompt",
                raw_name,
                exc,
            )
            return ApplyDecisionResult(ok=False, reason=str(exc))
        logger.info("Auto-rejected %s (%s) run_id=%s", raw_name, reason, run_id)
        return ApplyDecisionResult(ok=True)
