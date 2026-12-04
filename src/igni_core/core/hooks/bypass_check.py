"""What Bypass mode's last check made of one call: a block message, and Laya's part in it."""

from __future__ import annotations

from pydantic import BaseModel

from igni_core.core.utils.audit import GuardJudgment


class GuardCheck(BaseModel):
    """The block message, ``None`` when the call runs, and Laya's judgment when it was asked."""

    message: str | None = None
    judgment: GuardJudgment | None = None


__all__ = ["GuardCheck"]
