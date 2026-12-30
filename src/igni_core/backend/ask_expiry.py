"""A person's asks expire: each is declined once its ``expires_at`` passes (CORE-7).

Every ask carries when igni stops waiting on the person
(``core/approvals/ask_stamp.py``): its tier rule's ``ttl_seconds``, or the
24 hours an ask published to DocChain always had. Guard asks under an
unattended policy were already declined after ``guard_wait_seconds``; a
person's asks waited for ever. Now:

* the main agent's ask, and a sub-agent's read back after a restart, is
  declined here, by a loop over the project's approval journal, once its
  time has passed: as nobody's answer (the model reads that the request
  expired), every window told it is resolved, the run continued as a
  refusal continues it (:meth:`HitlController.expire_due`);
* a question a run waits on in this process — a sub-agent's, or a call the
  Bypass guard or the permission pipeline put to the person — ends by its
  own wait, bounded by the same time, the way a guard ask ends when its wait
  runs out (:meth:`SubAgentHITLCoordinator.wait_answered`).

An ask kept for DocChain is settled ``expired`` there first, so a decision
read at the same moment is never acted on (:meth:`DocChainApprovals.expired`).
DocChain itself has no way for igni to withdraw it: it stays pending there.

The loop looks every :attr:`AskExpiry.INTERVAL_SECONDS`, when it is kicked,
and when a suspended VM comes back (``ActivityRegistry.on_rearm``). It tells
the platform when the next ask expires, so a suspended VM is woken for it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, ClassVar

from igni_core.backend.docchain_approvals import DocChainApprovals
from igni_core.core.activity import ActivityRegistry, background
from igni_core.core.approvals.journal import ApprovalJournal

logger = logging.getLogger(__name__)


class AskExpiry:
    """Declines the asks of one project's sessions whose time has passed."""

    #: Who asks the platform to wake a suspended VM for the next expiry.
    HOLDER: ClassVar[str] = "approvals-expiry"
    #: How often the loop looks, whatever else happens.
    INTERVAL_SECONDS: ClassVar[float] = 15.0

    def __init__(
        self,
        *,
        journal: ApprovalJournal,
        orchestrator: Any,
        docchain: Callable[[], DocChainApprovals | None] = DocChainApprovals.current,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._journal = journal
        self._orchestrator = orchestrator
        self._docchain = docchain
        self._clock = clock
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._task is None:
            self._task = background.daemon(self._loop(), name="approvals-expiry")
            ActivityRegistry.shared().on_rearm(self.kick)

    async def stop(self) -> None:
        ActivityRegistry.shared().off_rearm(self.kick)
        ActivityRegistry.shared().wake(self.HOLDER, None)
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    def kick(self) -> None:
        """Look now: a suspended VM came back, or an ask may have expired."""
        self._wake.set()

    async def _loop(self) -> None:
        while True:
            try:
                await self.expire_due()
            except Exception:  # noqa: BLE001 — the loop outlives any one round
                logger.exception("declining expired asks failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=self._next_look())
            self._wake.clear()

    async def expire_due(self) -> list[str]:
        """Decline every ask whose time has passed; the ids of those put to their sessions to decline."""
        now = int(self._clock())
        by_session: dict[str, list[str]] = {}
        for ask in self._journal.expired(now):
            by_session.setdefault(ask.session_id, []).append(ask.requirement_id)
        declined: list[str] = []
        for session_id, requirement_ids in by_session.items():
            try:
                declined += await self._expire_in(session_id, requirement_ids, now)
            except Exception:  # noqa: BLE001 — one session's failure leaves the others' asks to expire
                logger.exception("declining the expired asks of session %s failed", session_id)
        self._publish_wake(now)
        return declined

    async def _expire_in(self, session_id: str, requirement_ids: list[str], now: int) -> list[str]:
        runtime = await self._orchestrator.pool.get_or_create(session_id)
        controllers = runtime.backend.controllers
        hitl = controllers.hitl
        if not hitl.expirable(now):
            # Each is a question a run here waits on, which ends by its own wait.
            return []
        approvals = self._docchain()
        if approvals is not None:
            for requirement_id in requirement_ids:
                await approvals.expired(requirement_id)
        logger.info("asks %s of session %s expired; declining them", requirement_ids, session_id)
        controllers.runs.continue_released(lambda: hitl.expire_due(now))
        return requirement_ids

    def _next_look(self) -> float:
        """Seconds to the next look: the next expiry, at most :attr:`INTERVAL_SECONDS`."""
        now = self._clock()
        upcoming = self._journal.next_expiry(int(now))
        if upcoming is None:
            return self.INTERVAL_SECONDS
        return max(0.0, min(self.INTERVAL_SECONDS, upcoming - now))

    def _publish_wake(self, now: int) -> None:
        """Ask the platform to wake a suspended VM when the next ask expires; withdrawn when none waits."""
        upcoming = self._journal.next_expiry(now)
        ActivityRegistry.shared().wake(
            self.HOLDER,
            datetime.fromtimestamp(upcoming, UTC) if upcoming is not None else None,
            "an approval request expires",
        )


__all__ = ["AskExpiry"]
