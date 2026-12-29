"""``PreToolUse`` / ``PostToolUse`` around a sub-agent's or a team member's tool calls.

HOOKS.md: ``PreToolUse`` fires "before any tool call". The main agent's
calls go through :class:`~igni_core.core.hooks.tool_hook.ToolEventHook`;
an agent ``spawn_agent`` or ``spawn_team`` starts carries only the audit
hook, so its calls fired neither event and a PreToolUse security hook
never saw them, let alone blocked one (campaign R128).

The permission side of those calls is decided at their pause
(:class:`~igni_core.core.sub_agent_hitl.SubAgentHITLCoordinator`); this
hook adds the configured hooks, with the answers the main agent's
``PreToolUse`` stage gives, and Bypass mode's last check. Bypass never
pauses, so a sub-agent's ``curl | sh`` reached no check at all: the model
could get past the guard by delegating (campaign R128).

``safety.protected_paths`` and ``safety.blocked_commands`` are checked here
too, as in the main pipeline: after the hooks, whatever they answered. A
sub-agent could otherwise write ``.igni/settings.json`` or run a blocked
command the main agent is refused, by being the one delegated to.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from typing import Any, Protocol

from igni_core.core.hooks.bypass_guard import BypassGuard
from igni_core.core.hooks.events import HookEvent
from igni_core.core.hooks.executor import HookExecutor
from igni_core.core.hooks.hook_firer import HookFirer
from igni_core.core.hooks.permission.blocked_command_stage import BlockedCommandStage
from igni_core.core.hooks.permission.context import ToolCallContext
from igni_core.core.hooks.permission.outcome import Block
from igni_core.core.hooks.permission.protected_path_stage import ProtectedPathStage
from igni_core.core.hooks.permission.stage import PermissionStage
from igni_core.core.hooks.queue.agno_adapter import AgnoCallableAdapter
from igni_core.core.hooks.schemas import PermissionDecision
from igni_core.core.hooks.tool_audit_hook import ToolAuditHook
from igni_core.core.hooks.tool_events import (
    PostToolUseFailurePayload,
    PostToolUsePayload,
    PreToolUsePayload,
)
from igni_core.core.limits.current_turn import current
from igni_core.core.limits.tool_gate import ToolLimitGate
from igni_core.core.utils.tool_audit import ToolAudit

#: The session's Bypass guard, read per call: a reload builds a new one.
BypassGuardRef = Callable[[], BypassGuard | None]
#: Whether the session is in ``unchecked`` mode, read per call.
UncheckedRef = Callable[[], bool]


class SafetyLists(Protocol):
    """The two safety lists a call is held against (``settings.safety``)."""

    protected_paths: list[str]
    blocked_commands: list[str]


def safety_of(settings: Any) -> SafetyLists | None:
    """``settings.safety``: every :class:`Settings` has one; a stand-in
    built for a test may not, and then the lists are left out."""
    return getattr(settings, "safety", None)


def _safety_stages(safety: SafetyLists | None) -> tuple[PermissionStage, ...]:
    """The main pipeline's two always-run safety stages, from ``safety``."""
    if safety is None:
        return ()
    return (
        ProtectedPathStage(list(safety.protected_paths)),
        BlockedCommandStage(list(safety.blocked_commands)),
    )


class SubAgentToolHook(AgnoCallableAdapter):
    """Agno tool hook: the configured tool hooks, around one sub-agent call."""

    def __init__(
        self,
        executor: HookExecutor | None,
        session_id: str,
        bypass_guard: BypassGuardRef | None = None,
        safety: SafetyLists | None = None,
        unchecked: UncheckedRef | None = None,
        audit: ToolAudit | None = None,
    ) -> None:
        self._mark_as_coroutine()
        self._firer = HookFirer(executor, session_id) if executor is not None else None
        self._bypass_guard = bypass_guard
        self._safety_stages = _safety_stages(safety)
        self._unchecked = unchecked
        #: The audit of the hook this one wraps: told when a person allowed a call
        #: the guard asked about, as that hook sees only that it runs.
        self._audit = audit
        self._gate = ToolLimitGate()

    @classmethod
    def on(
        cls,
        hooks: list[Any] | None,
        executor: HookExecutor | None,
        session_id: str,
        bypass_guard: BypassGuardRef | None = None,
        safety: SafetyLists | None = None,
        unchecked: UncheckedRef | None = None,
    ) -> list[Any]:
        """``hooks`` with this one first, outermost; unchanged with no
        executor, no guard and no safety lists. The audit is the one
        ``hooks``' :class:`ToolAuditHook` writes to, when they carry one."""
        existing = list(hooks or [])
        if executor is None and bypass_guard is None and safety is None:
            return existing
        if any(isinstance(h, cls) for h in existing):
            return existing
        audit = next((h.audit for h in existing if isinstance(h, ToolAuditHook)), None)
        return [cls(executor, session_id, bypass_guard, safety, unchecked, audit), *existing]

    async def __call__(
        self,
        name: str = "",
        func: Callable[..., Any] | None = None,
        args: dict[str, Any] | None = None,
        agent: Any = None,
        team: Any = None,
        **_: Any,
    ) -> Any:
        # Parameter names are Agno's (see AgnoCallableAdapter).
        call_args = args or {}
        limit = self._gate.check(current(), name, call_args)
        if limit is not None:
            return limit
        hook_allowed = False
        if self._firer is not None:
            pre = await self._firer.fire(
                HookEvent.PRE_TOOL_USE, name, PreToolUsePayload.from_call(name, call_args)
            )
            refusal = self._refusal(name, pre.permission_decision, pre.should_continue, pre.message)
            if refusal is not None:
                return refusal
            hook_allowed = pre.permission_decision is PermissionDecision.ALLOW
        # Always run, as in the main pipeline: a hook's allow does not unlock them.
        # Only ``unchecked`` mode skips them, and the guard with them.
        ctx = ToolCallContext(name=name, func=func, args=call_args, agent=agent, team=team)
        unchecked = self._unchecked is not None and self._unchecked()
        for stage in () if unchecked else self._safety_stages:
            outcome = await stage.evaluate(ctx)
            if isinstance(outcome, Block):
                return outcome.message
        # As in the main agent's pipeline: last, and a hook's allow skips it.
        guard = self._bypass_guard() if self._bypass_guard is not None and not unchecked else None
        if guard is not None and not hook_allowed:
            caller = getattr(agent, "name", None)
            checked = await guard.review(name, call_args, [caller] if caller else [])
            if checked.message is not None:
                return checked.message
            if checked.person_allowed and self._audit is not None:
                self._audit.guard_allowed.record(name, call_args)
        try:
            result = func(**call_args) if func is not None else None
            if inspect.isawaitable(result):
                result = await result
        except Exception as exc:
            if self._firer is not None:
                await self._firer.fire(
                    HookEvent.POST_TOOL_USE_FAILURE,
                    name,
                    PostToolUseFailurePayload.from_exception(name, call_args, exc),
                )
            raise
        if self._firer is not None:
            await self._firer.fire(
                HookEvent.POST_TOOL_USE,
                name,
                PostToolUsePayload.from_result(name, call_args, result),
            )
        return result

    @staticmethod
    def _refusal(
        name: str, decision: PermissionDecision, should_continue: bool, message: str
    ) -> str | None:
        """What the main agent's ``PreToolUse`` stage answers for the same hook result."""
        if decision is PermissionDecision.DENY:
            return message or f"Blocked: '{name}' denied by PreToolUse hook"
        if decision is PermissionDecision.ASK:
            return message or (
                f"Blocked: a PreToolUse hook asked for confirmation of '{name}', "
                "and hooks have no way to prompt the user. Ask the user directly, or "
                "have the hook return allow/deny."
            )
        if not should_continue and decision is not PermissionDecision.ALLOW:
            return message or "Blocked by PreToolUse hook"
        return None


__all__ = ["BypassGuardRef", "SafetyLists", "SubAgentToolHook", "UncheckedRef", "safety_of"]
