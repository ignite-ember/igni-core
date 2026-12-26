"""Holds a confirmed main-agent call to the call the person approved.

What the person approved is their edited arguments when they edited the
call, else the call the request named (its ``action_digest``). When their
yes is accepted the requirement must be that call — it waited in memory,
or in a journal row a restart read it back from — and the approval is
kept for the tool hook, which holds the call to it as it runs
(``core/approvals/approved_actions.py``).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict

from igni_core.backend.schemas_hitl import RequirementTool
from igni_core.core.approvals.approved_actions import (
    ActionBinding,
    ApprovedAction,
    ApprovedActions,
)
from igni_core.core.observability import OtelRuntime
from igni_core.core.paths import MAIN_AGENT_NAME
from igni_core.core.utils.tool_audit import DecidedBy
from igni_core.protocol import messages as msg

if TYPE_CHECKING:
    from igni_core.backend.schemas_pause import PendingRequirement


class BoundAnswer(BaseModel):
    """What one answer binds: the refusal when the call is not the one
    approved, else the approval the tool hook holds the call to (``None``
    when there is nothing to hold it to)."""

    model_config = ConfigDict(frozen=True)

    refusal: str = ""
    approved: ApprovedAction | None = None


class ApprovalBinder:
    """Binds the person's yes to its call, for one session's main agent."""

    def __init__(self, session: Any) -> None:
        self._session = session

    @property
    def _approved(self) -> ApprovedActions | None:
        approved = getattr(self._session, "approved_actions", None)
        return approved if isinstance(approved, ApprovedActions) else None

    def bind(self, d: msg.HITLDecision, entry: PendingRequirement) -> BoundAnswer:
        """What ``d`` binds ``entry``'s call to, read before ``d`` is applied.

        A refusal is audited here: the call is rejected, never run.
        """
        binding = self._binding(d, entry)
        if binding is None:
            return BoundAnswer()
        tool = RequirementTool.of(entry.req)
        refusal = binding.refusal(tool.name, tool.args)
        if refusal:
            self._audit(tool)
            return BoundAnswer(refusal=refusal)
        return BoundAnswer(
            approved=ApprovedAction(
                tool_name=binding.tool_name,
                action_digest=binding.action_digest,
                requirement_id=d.requirement_id,
                run_id=entry.run_id or "",
            )
        )

    def keep(self, bound: BoundAnswer) -> None:
        """The answer was applied: its call is to run as approved, which the tool hook holds it to."""
        if bound.approved is not None and self._approved is not None:
            self._approved.approve(bound.approved)

    @staticmethod
    def _binding(d: msg.HITLDecision, entry: PendingRequirement) -> ActionBinding | None:
        """What ``d`` approves; ``None`` for a rejection, and for a request
        from an igni before requests named their call: there is nothing to
        hold it to."""
        if not msg.HITLAction(d.action).is_confirm():
            return None
        if not getattr(entry.req, "needs_confirmation", True):
            return None  # a question for input, not a call to run
        asked = entry.request.action_digest if entry.request is not None else ""
        if not asked and d.edited_args is None:
            return None
        return ActionBinding.approved(RequirementTool.of(entry.req).name, asked, d.edited_args)

    def forget_run(self, run_id: str) -> None:
        """``run_id``'s continuation ended: an approved call it did not run is waited for no more."""
        if self._approved is not None:
            self._approved.forget_run(run_id)

    def _audit(self, tool: RequirementTool) -> None:
        """Audit a paused call refused for running with other arguments than were approved."""
        OtelRuntime.note_refused(tool.name)
        audit = getattr(self._session, "tool_audit", None)
        if audit is None:
            return
        evaluator = getattr(self._session, "permission_evaluator", None)
        mode = getattr(getattr(evaluator, "mode", None), "value", None)
        audit.refused(
            agent=MAIN_AGENT_NAME,
            tool=tool.name,
            args=tool.args,
            decided_by=DecidedBy.APPROVAL_BINDING,
            mode=str(mode) if mode is not None else None,
            reason=ActionBinding.REASON,
        )


__all__ = ["ApprovalBinder", "BoundAnswer"]
