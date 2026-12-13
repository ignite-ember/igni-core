"""Plan-mode decision recording — coordinator class only.

Owns the persist-then-mode-flip flow for a user's approve /
dismiss decision on a plan the agent submitted via
``exit_plan_mode``. Session composes one
:class:`PlanCoordinator` instance, handed a :class:`PlanDeps`.

Side-effect ordering matters and is now an ENFORCED contract
rather than a "log-and-hope": the persistence write happens
BEFORE the mode flip so a crash mid-flip doesn't leave the user
with ``mode=default`` and no recorded approval — the original
bug that motivated persisting these decisions in the first
place. If the DB write fails on the approve path, the mode
flip is ABORTED and the coordinator returns
:class:`PlanDecisionResult` with ``ok=False``. This is a
semantic tightening of the pre-refactor "swallow-and-flip"
behaviour and matches the top-of-file invariant.

The wire shapes — :class:`PlanDecisionResult` (return envelope)
and :class:`PlanDecidedEvent` (broadcast event) — live in
:mod:`~igni_core.core.session.schemas` alongside sibling
coordinator wire types (:class:`CompactResult`,
:class:`LoopAdvance`). The re-export at the bottom of this
module keeps ``from igni_core.core.session.plan_ops import
PlanDecisionResult`` working for legacy callers.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass

from igni_core.core.activity import background
from igni_core.core.session.broadcast import BroadcastBus
from igni_core.core.session.persistence import SessionPersistence
from igni_core.core.session.schemas import (
    PermissionModeSwitch,
    PlanDecidedEvent,
    PlanDecisionResult,
)
from igni_core.core.tools.plan import PlanDecision, PlanStore

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PlanDeps:
    """What recording a plan decision touches.

    * ``plan_store`` / ``persistence`` — where the decision is kept and
      written; ``None`` makes a decision fail with a reason instead.
    * ``bus`` — where :class:`PlanDecidedEvent` goes.
    * ``leave_plan`` — the mode coordinator's way out of plan mode: back
      to the mode before it, held to the VM's policy and the
      organisation's floor.
    """

    plan_store: PlanStore | None
    persistence: SessionPersistence | None
    bus: BroadcastBus
    leave_plan: Callable[[], PermissionModeSwitch]


class PlanCoordinator:
    """Owns the persist-then-mode-flip flow for plan decisions."""

    def __init__(self, deps: PlanDeps) -> None:
        self._deps = deps
        self._research_armed = False

    @property
    def research_armed(self) -> bool:
        return self._research_armed

    def arm_research(self, armed: bool) -> None:
        """Arm or disarm the plan-mode researcher nudge for the next turn."""
        self._research_armed = armed

    def consume_research_flag(self) -> bool:
        """Whether the nudge is armed, disarming it."""
        armed, self._research_armed = self._research_armed, False
        return armed

    async def approve(self, run_id: str) -> PlanDecisionResult:
        """Record the user's approval and flip out of plan mode."""
        return await self._record(run_id, PlanDecision.APPROVED, flip_mode=True)

    def approve_by_mode(self, run_id: str) -> PlanDecisionResult:
        """Approve the plan as the mode it returns to approves every ask, without a person.

        The mode leaves plan at once, so the run that carries the plan out
        is decided in it; the decision is kept in the background.
        """
        store = self._deps.plan_store
        if not run_id or store is None or store.decisions.get(run_id) is not None:
            return PlanDecisionResult(
                run_id=run_id, decision=PlanDecision.APPROVED, ok=False, error="nothing to approve"
            )
        store.set_decision(run_id, PlanDecision.APPROVED)
        persistence = self._deps.persistence
        if persistence is not None:
            background.start_if_running(
                persistence.save_plan_decisions(store.decisions_snapshot()),
                holder="plan-decision",
                reason="keeping the plan the mode approved",
            )
        mode_status = self._deps.leave_plan().text
        logger.info("plan of run %s approved by the session's mode (%s)", run_id, mode_status)
        self._deps.bus.emit(PlanDecidedEvent(run_id=run_id, decision=PlanDecision.APPROVED))
        return PlanDecisionResult(
            run_id=run_id, decision=PlanDecision.APPROVED, mode_status=mode_status
        )

    async def dismiss(self, run_id: str) -> PlanDecisionResult:
        """Record the user's dismissal (they want to iterate on the
        plan, so we do NOT flip the mode)."""
        return await self._record(run_id, PlanDecision.DISMISSED, flip_mode=False)

    async def _record(
        self,
        run_id: str,
        decision: PlanDecision,
        *,
        flip_mode: bool,
    ) -> PlanDecisionResult:
        """Common body for :meth:`approve` / :meth:`dismiss`.

        Returns a :class:`PlanDecisionResult` envelope on every
        path — including validation refusals and DB failures on
        the flip path. Callers key on ``result.ok`` to decide
        whether to surface a success confirmation or an inline
        error to the FE.
        """
        if not run_id:
            return PlanDecisionResult(
                run_id=run_id,
                decision=decision,
                ok=False,
                error="run_id must be non-empty",
            )
        deps = self._deps
        store = deps.plan_store
        if store is None:
            return PlanDecisionResult(
                run_id=run_id,
                decision=decision,
                ok=False,
                error="plan_store not initialised on this session",
            )
        persistence = deps.persistence
        if persistence is None:
            return PlanDecisionResult(
                run_id=run_id,
                decision=decision,
                ok=False,
                error="persistence not initialised on this session",
            )
        previous = store.decisions.get(run_id)
        store.set_decision(run_id, decision)
        # Persist BEFORE flipping mode so a crash mid-flip doesn't
        # leave the user with mode=default but no recorded approval —
        # the original bug that motivated persisting these decisions.
        # ``decisions_snapshot`` returns a typed :class:`PlanDecisionsBlob`
        # which persistence dumps at its own boundary — the caller-side
        # dict comprehension is gone (Rule 1).
        blob = store.decisions_snapshot()
        result = await persistence.save_plan_decisions(blob)
        if not result.ok:
            # On the approve path, the persist-before-flip invariant
            # is load-bearing: if we flipped the mode without a
            # recorded approval, a restart would surface the original
            # "mode=default with pending plan" bug. Abort the flip
            # and surface the error via the Pattern-3 envelope.
            reason = result.error or "persist failed"
            if flip_mode:
                # Not recorded, so not decided: the plan stays pending.
                store.forget_decision(run_id, previous)
                logger.warning(
                    "plan decision persist failed on approve path — "
                    "mode flip aborted to preserve invariant: %s",
                    reason,
                )
                return PlanDecisionResult(
                    run_id=run_id,
                    decision=decision,
                    ok=False,
                    error=f"persist failed, mode flip aborted: {reason}",
                )
            # Dismiss path — no mode flip to guard, best-effort
            # persistence loss is acceptable (the next decision
            # rewrites the blob anyway).
            logger.debug("plan decision persist failed: %s", reason)
        mode_status = ""
        if flip_mode:
            # Out of plan mode to the mode before it. An organisation's
            # floor still holds: a plan-mode floor keeps the session in
            # plan mode and ``mode_status`` says why.
            mode_status = deps.leave_plan().text
        deps.bus.emit(PlanDecidedEvent(run_id=run_id, decision=decision))
        return PlanDecisionResult(
            run_id=run_id,
            decision=decision,
            mode_status=mode_status,
        )


# ── Legacy re-export ─────────────────────────────────────────
#
# :class:`PlanDecisionResult` now lives in
# :mod:`~igni_core.core.session.schemas` alongside sibling
# coordinator wire types. The re-export below keeps existing
# ``from igni_core.core.session.plan_ops import
# PlanDecisionResult`` imports working.

__all__ = ["PlanCoordinator", "PlanDecisionResult", "PlanDeps"]
