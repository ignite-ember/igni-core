"""What Bypass mode's last check made of one call: a block message, and Laya's part in it."""

from __future__ import annotations

from pydantic import BaseModel

from igni_core.core.utils.audit import GuardJudgment


class GuardCheck(BaseModel):
    """The block message, ``None`` when the call runs, and Laya's judgment when it was asked.

    ``person_allowed`` says the check put the call to the person, in igni's
    window or, with ``approvals.remote``, on a phone, and they allowed it:
    then the person decided that the call runs, not Bypass mode.
    """

    message: str | None = None
    judgment: GuardJudgment | None = None
    person_allowed: bool = False


__all__ = ["GuardCheck"]
