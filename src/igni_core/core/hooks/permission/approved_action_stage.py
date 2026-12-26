"""A call the person approved runs only as they approved it."""

from __future__ import annotations

from igni_core.core.hooks.permission.context import ToolCallContext
from igni_core.core.hooks.permission.outcome import Block, Continue, StageOutcome
from igni_core.core.hooks.permission.stage import PermissionStage
from igni_core.core.utils.tool_audit import DecidedBy


class ApprovedActionStage(PermissionStage):
    """Refuses an approved call whose arguments are no longer the ones approved.

    The last stage, so it reads the arguments the call is about to run with:
    after an extension's ``PreToolUse`` hook rewrote them, if one did. Neither
    a hook's ``allow`` nor ``unchecked`` mode skips it: it holds the person's
    own answer, not a policy. A call nobody approved (``ctx.approved`` unset)
    passes untouched.
    """

    async def evaluate(self, ctx: ToolCallContext) -> StageOutcome:
        if ctx.approved is None:
            return Continue()
        refusal = ctx.approved.refusal(ctx.name, ctx.args)
        if not refusal:
            return Continue()
        return Block(
            refusal,
            by=DecidedBy.APPROVAL_BINDING,
            reason=ctx.approved.REASON,
        )
