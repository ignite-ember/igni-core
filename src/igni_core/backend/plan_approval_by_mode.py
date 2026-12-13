"""A plan the agent submits in Auto is approved by the mode it returns to, as every other ask there is."""

from __future__ import annotations

import logging
from collections.abc import MutableSequence
from typing import TYPE_CHECKING, ClassVar

from igni_core.core.paths import MAIN_AGENT_NAME
from igni_core.core.tools.plan.schemas import PlanSubmittedEvent
from igni_core.core.utils.tool_audit import DecidedBy

if TYPE_CHECKING:
    from igni_core.core.session.broadcast import BroadcastEvent
    from igni_core.core.session.core import Session

logger = logging.getLogger(__name__)


class PlanApprovalByMode:
    """Approves a submitted plan when its session returns to Auto, and queues the turn that carries it out."""

    #: What the app sends when a person approves a plan: the words the agent knows.
    APPROVED: ClassVar[str] = "Plan approved — execute it now."

    def __init__(self, session: Session, queue: MutableSequence[str] | None) -> None:
        self._session = session
        self._queue = queue

    def wire(self) -> None:
        """Watch the session's broadcasts for a plan submitted."""
        self._session.broadcast_bus.register(self.on_event)

    def on_event(self, event: BroadcastEvent) -> None:
        """A plan submitted in a run, after the run: approve it when the mode it returns to would."""
        if not isinstance(event, PlanSubmittedEvent) or not event.run_id or self._queue is None:
            return
        session = self._session
        if not session.mode.plan_approved_by_mode():
            return
        result = session.plan.approve_by_mode(event.run_id)
        if not result.ok:
            return
        mode = session.permission_evaluator.mode.value
        session.tool_audit.ran(
            agent=MAIN_AGENT_NAME,
            tool="exit_plan_mode",
            args=None,
            decided_by=DecidedBy.MODE,
            mode=mode,
            reason="plan approved by the session's mode",
            duration_ms=0.0,
        )
        self._queue.append(self.APPROVED)
        logger.info("plan of run %s approved in %s; carrying it out next", event.run_id, mode)


__all__ = ["PlanApprovalByMode"]
