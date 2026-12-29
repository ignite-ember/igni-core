"""An ask nobody here can answer waits for a phone, when the pack says so (CORE-8).

A run with nobody to ask — a scheduled run in Auto or Strict with no window
open, or any run under an unattended approvals policy nobody is connected to
— used to refuse every ask at once. With the group pack's
``approvals.remote`` on, and a phone someone who decides it has, the ask
waits instead: it is published to DocChain, a phone decides it there, and the
decision is read back as any DocChain decision is (CORE-4), which answers
the ask and lets the run go on. The wait ends at the ask's ``expires_at``
(CORE-7) like any other.

Off, or no phone: the refusal as before. Who decides is who the published
ask names: the pack's ``approvals.approvers`` when it names any, else the
person whose run asked. "A phone" is an active device key of one of them,
as igni server lists them; whoever igni server cannot say about (not signed
in, unreachable, a malformed answer) is taken to have none, so an ask is
never left waiting on a phone that may not exist.

The core only asks here; the backend process that can publish to DocChain
and read its decisions back (``backend/docchain_approvals.py``) provides the
answers. A process without one — a headless ``igni -m`` — has no remote
approval, and refuses as before.
"""

from __future__ import annotations

import logging
from typing import ClassVar, Protocol

from igni_core.protocol import messages as msg

logger = logging.getLogger(__name__)


class RemoteDecider(Protocol):
    """Where an ask nobody here can answer is sent to be decided on a phone."""

    async def remote_refusal(self) -> str | None:
        """Why an ask raised now cannot wait for the phone; ``None`` when it can."""
        ...

    async def publish_remote(
        self, session_id: str, requirement_id: str, request: msg.HITLRequest, run_id: str
    ) -> bool:
        """Send the ask to be decided on the phone; whether it was kept to publish."""
        ...

    async def stopped_waiting(self, requirement_id: str) -> bool:
        """The ask ended unanswered here: no decision read from now on acts on it."""
        ...


class RemoteApproval:
    """The process's one way to the person's phone, when it has one."""

    _decider: ClassVar[RemoteDecider | None] = None

    @classmethod
    def provide(cls, decider: RemoteDecider) -> None:
        cls._decider = decider

    @classmethod
    def withdraw(cls, decider: RemoteDecider) -> None:
        if cls._decider is decider:
            cls._decider = None

    @classmethod
    async def available(cls) -> bool:
        """Whether an ask nobody here can answer waits for the phone instead of being refused."""
        decider = cls._decider
        if decider is None:
            return False
        try:
            refusal = await decider.remote_refusal()
        except Exception:  # noqa: BLE001 — fail closed: the ask is refused as before
            logger.exception("reading whether an ask can wait for the phone failed")
            return False
        if refusal is not None:
            logger.info("an ask nobody here can answer is refused: %s", refusal)
            return False
        return True

    @classmethod
    async def publish(
        cls, session_id: str, requirement_id: str, request: msg.HITLRequest, run_id: str
    ) -> bool:
        """Send the ask to the phone; ``False`` when it could not be, and it is refused."""
        decider = cls._decider
        if decider is None:
            return False
        try:
            return await decider.publish_remote(session_id, requirement_id, request, run_id)
        except Exception:  # noqa: BLE001 — fail closed
            logger.exception("sending ask %s to the phone failed", requirement_id)
            return False

    @classmethod
    async def stopped_waiting(cls, requirement_id: str) -> None:
        decider = cls._decider
        if decider is None:
            return
        try:
            await decider.stopped_waiting(requirement_id)
        except Exception:  # noqa: BLE001 — the ask has ended here either way
            logger.exception("settling ask %s that ended unanswered failed", requirement_id)


__all__ = ["RemoteApproval", "RemoteDecider"]
