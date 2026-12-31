"""Answers a workflow script's ``tool()`` calls: one tool, run without a model turn."""

from __future__ import annotations

import inspect
import logging
import time
from contextlib import nullcontext
from typing import TYPE_CHECKING, Any

from agno.tools.function import ToolResult
from agno.tools.toolkit import Toolkit
from pydantic_core import PydanticSerializationError

from igni_core.backend.schemas_workflow_events import AgentResponseMessage, ToolRequestEvent
from igni_core.core.config.group_policy.gate import RunGate
from igni_core.core.config.permission_eval.schemas import PermissionDecision
from igni_core.core.mcp.step_id import StepId
from igni_core.core.sandbox_approvals.in_effect import ApprovalsInEffect
from igni_core.core.shell_secrets.holder import ShellSecrets
from igni_core.core.shell_secrets.scope import SecretScope
from igni_core.core.utils.tool_audit import DecidedBy

if TYPE_CHECKING:
    from collections.abc import Callable

    from igni_core.backend.workflow_hitl import WorkflowApprovalRelay
    from igni_core.core.sandbox_approvals.schemas import RunApprovals
    from igni_core.core.session.core import Session

logger = logging.getLogger(__name__)

#: igni's own tools a script may call directly; every MCP tool may be called too.
BUILT_IN_TOOLS: frozenset[str] = frozenset({"fetch_url", "fetch_json", "read_document"})

#: The audit's name for who made the call.
CALLER = "workflow"


class WorkflowToolBridge:
    """Runs one ``tool_request`` as an agent's call would be decided: by the run's policy.

    The rules allow or refuse it; one they leave to a person is asked of the
    person, through the workflow's approval relay. Every request gets a
    reply, ``ok=false`` when the call was refused or failed.
    """

    def __init__(
        self,
        session: Session,
        gate: RunGate,
        relay: WorkflowApprovalRelay | None = None,
        *,
        approvals: RunApprovals | None = None,
        secrets: list[str] | None = None,
    ) -> None:
        self._session = session
        self._gate = gate
        self._relay = relay
        self._approvals = approvals
        self._secrets = secrets

    async def answer(self, request: ToolRequestEvent) -> AgentResponseMessage:
        payload = request.payload
        if payload.rejected_because:
            return AgentResponseMessage.refusal(
                payload.id, f"tool request invalid: {payload.rejected_because}"
            )
        refusal = self._gate.reason
        if refusal:
            return AgentResponseMessage.refusal(payload.id, refusal)
        name, args = payload.name, dict(payload.args)
        if not (name.startswith("mcp_") or name in BUILT_IN_TOOLS):
            return AgentResponseMessage.refusal(
                payload.id,
                f"tool() calls an MCP tool or one of {', '.join(sorted(BUILT_IN_TOOLS))}; "
                f"{name!r} is for an agent: use agent()",
            )
        entrypoint = self._entrypoint(name)
        if entrypoint is None:
            return AgentResponseMessage.refusal(
                payload.id, f"no tool {name!r} in this session (is its MCP server connected?)"
            )
        with (
            ApprovalsInEffect.for_run(self._approvals),
            SecretScope.for_run(self._secrets),
            StepId.of(request.run_id, payload.step.name) if payload.step else nullcontext(),
        ):
            why_not = await self._decide(name, args, payload.label or CALLER)
            if why_not:
                return AgentResponseMessage.refusal(payload.id, why_not)
            return await self._run(payload.id, name, args, entrypoint)

    def _entrypoint(self, name: str) -> Callable[..., Any] | None:
        """The callable behind the tool ``name`` the session's team holds."""
        team = self._session.main_team
        for item in getattr(team, "tools", None) or []:
            functions: dict[str, Any] = {}
            if isinstance(item, Toolkit):
                functions = {**item.functions, **item.async_functions}
            found = functions.get(name)
            if found is not None and callable(found.entrypoint):
                return found.entrypoint  # type: ignore[no-any-return]
        return None

    async def _decide(self, name: str, args: dict[str, Any], caller: str) -> str:
        """Why the call may not run, or ``""``: the rules first, then the person."""
        evaluator = self._session.permission_evaluator
        if evaluator is None:
            return "no permission policy to decide the call by"
        decision = evaluator.evaluate_outcome(name, args)
        if decision.decision is PermissionDecision.ALLOW:
            return ""
        audit = self._session.tool_audit
        if decision.decision is PermissionDecision.DENY:
            if audit is not None:
                audit.refused(
                    agent=CALLER,
                    tool=name,
                    args=args,
                    decided_by=DecidedBy.of_policy(decision.source),
                    mode=evaluator.mode.value,
                    reason=decision.reason,
                )
            return f"{name} was refused: {decision.reason}"
        answer = await self._ask_person(name, args, caller)
        if answer is None:
            return f"{name} needs an approval, and nobody can answer"
        if not answer:
            if audit is not None:
                audit.refused(
                    agent=CALLER,
                    tool=name,
                    args=args,
                    decided_by=DecidedBy.PERSON,
                    mode=evaluator.mode.value,
                )
            return f"{name} was declined"
        return ""

    async def _ask_person(self, name: str, args: dict[str, Any], caller: str) -> bool | None:
        if self._relay is not None:
            await self._relay.open()
        try:
            return await self._session.approval.ask(  # type: ignore[no-any-return]
                name, args, f"The workflow wants to run {name}.", [caller]
            )
        finally:
            if self._relay is not None:
                await self._relay.close()

    async def _run(
        self, request_id: str, name: str, args: dict[str, Any], entrypoint: Callable[..., Any]
    ) -> AgentResponseMessage:
        started = time.monotonic()
        error_type: str | None = None
        try:
            result = entrypoint(**args)
            if inspect.isawaitable(result):
                result = await result
        except Exception as exc:  # a tool that fails is a failed call, for the script to see
            error_type = type(exc).__name__
            return AgentResponseMessage.failure(request_id, f"{name} failed: {exc}")
        finally:
            self._audit_ran(name, args, started, error_type)
        reply = AgentResponseMessage.success(request_id, _data(ShellSecrets.masked(result)))
        try:
            reply.model_dump_json()
        except PydanticSerializationError as exc:
            return AgentResponseMessage.refusal(request_id, f"{name}'s result is not JSON: {exc}")
        return reply

    def _audit_ran(
        self, name: str, args: dict[str, Any], started: float, error_type: str | None
    ) -> None:
        audit = self._session.tool_audit
        evaluator = self._session.permission_evaluator
        if audit is None:
            return
        audit.ran(
            agent=CALLER,
            tool=name,
            args=args,
            decided_by=DecidedBy.POLICY,
            mode=evaluator.mode.value if evaluator is not None else None,
            duration_ms=(time.monotonic() - started) * 1000,
            error_type=error_type,
        )


def _data(result: Any) -> Any:
    """A tool's result as the script reads it: an MCP result's text, or what it returned."""
    if isinstance(result, ToolResult):
        return result.content
    return result


__all__ = ["BUILT_IN_TOOLS", "WorkflowToolBridge"]
