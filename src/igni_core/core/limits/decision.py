"""What the budget says about one tool call."""

from __future__ import annotations

from pydantic import BaseModel

from igni_core.core.limits.limit_reason import LimitReason


class LimitDecision(BaseModel):
    """Whether one tool call may run, and what the model is told when it may not."""

    #: Whether the call may run.
    allowed: bool
    #: The limit the call crossed; ``None`` when it may run.
    reason: LimitReason | None = None
    #: The line the model is shown when the call may not run.
    message: str = ""
    #: Whether the model still owes an answer. The first refusal tells it
    #: to answer and the turn ends on that answer; a model that asks for
    #: another call after being told ends the turn there and now.
    last_chance: bool = False
