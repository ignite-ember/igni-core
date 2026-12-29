"""Bypass mode's last check, as a pipeline stage."""

from __future__ import annotations

from igni_core.core.hooks.bypass_guard import BypassGuard
from igni_core.core.hooks.permission.context import ToolCallContext
from igni_core.core.hooks.permission.outcome import Block, Continue, StageOutcome
from igni_core.core.hooks.permission.stage import PermissionStage
from igni_core.core.utils.tool_audit import DecidedBy

#: The audit's reason for a call the check put to the person and they allowed.
#: Never what the check flagged: that names the call's path or command, an
#: argument the audit leaves out.
ASKED_THE_PERSON = "Bypass mode's last check asked the person"


class BypassGuardStage(PermissionStage):
    """Puts a possibly harmful Bypass-allowed call to the person — see
    :mod:`~igni_core.core.hooks.bypass_guard`.

    Last in the pipeline, so an explicit deny, a protected path or a
    blocked command wins first; a hook's ``allow`` skips it. A call the
    person allowed when asked is theirs (``DecidedBy.PERSON``), not the
    mode's that let it reach the check.
    """

    skipped_when_unchecked = True

    skipped_by_hook_allow = True

    def __init__(self, guard: BypassGuard) -> None:
        self._guard = guard

    async def evaluate(self, ctx: ToolCallContext) -> StageOutcome:
        checked = await self._guard.review(ctx.name, ctx.args, ctx.agent_path)
        if checked.message:
            return Block(checked.message, by=DecidedBy.BYPASS_GUARD, guard=checked.judgment)
        if checked.person_allowed:
            return Continue(by=DecidedBy.PERSON, reason=ASKED_THE_PERSON, guard=checked.judgment)
        return Continue(guard=checked.judgment)
