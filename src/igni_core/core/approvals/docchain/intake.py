"""A decision recorded in DocChain settles the ask that waits on it (CORE-4).

Two ways in, both reading DocChain itself:

* igni server's ``approval_decided`` item, from DocChain's extension, when
  a decision is recorded — it wakes a suspended VM, and names only where to
  look (:class:`DocChainDecisionEvents`);
* every window attach, for the session's published asks DocChain has not
  settled yet (:meth:`DecisionIntake.on_attach`): an item lost, or one that
  came while DocChain could not be read, is caught up there.

What DocChain says is checked (:mod:`.check`). From the ask's signing
tier, an approval is acted on only once igni has checked the phone
signature DocChain keeps with it (:mod:`.device_signatures`, CORE-11):
otherwise the ask waits, and why is kept on its row. The first settling
decision wins: the ask is marked settled before the run is touched, so a
later entry — a withdrawal after an approval — never undoes a call that ran.
An approval continues the run as a window's yes would; a rejection,
withdrawal or expiry declines it as a window's no would. Both go through
``settle``, which the backend provides (``backend/docchain_approvals.py``).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from igni_core.core.approvals.docchain.check import verdict
from igni_core.core.approvals.docchain.client import (
    DocChainClient,
    DocChainRefused,
    DocChainUnavailable,
)
from igni_core.core.approvals.docchain.device_signatures import (
    DeviceKeysUnavailable,
    SignedApproval,
)
from igni_core.core.approvals.docchain.store import APPROVE, DECLINE, DocChainAsk, DocChainAsks
from igni_core.extensions.service_events import EventHandling, HandEvent, ServiceEvent

logger = logging.getLogger(__name__)

DOCCHAIN_EXTENSION = "igni.docchain"
APPROVAL_DECIDED = "approval_decided"

#: ``(session_id, requirement_id, approve, reason)``: settle the waiting ask; whether one waited.
Settle = Callable[[str, str, bool, str], Awaitable[bool]]


class DecisionIntake:
    def __init__(
        self,
        store: DocChainAsks,
        client: DocChainClient,
        settle: Settle,
        *,
        signed: SignedApproval | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._store = store
        self._client = client
        self._settle = settle
        # With no way to read phone keys, an approval at the signing tier is never acted on.
        self._signed = signed if signed is not None else SignedApproval(None, lambda: None)
        self._clock = clock

    async def on_item(self, payload: dict[str, Any]) -> str:
        """An ``approval_decided`` item's payload; what came of it, for the log."""
        slug = str(payload.get("slug") or "")
        ask = self._store.by_slug(slug) if slug else None
        if ask is None:
            return "not an ask of this igni"
        return await self.read(ask)

    async def on_attach(self, session_id: str) -> int:
        """Read every published ask of ``session_id`` DocChain has not settled; how many settled now."""
        settled = 0
        for ask in self._store.waiting_in(session_id):
            try:
                if (await self.read(ask)).startswith("settled"):
                    settled += 1
            except (DocChainUnavailable, DocChainRefused, DeviceKeysUnavailable) as failed:
                logger.info(
                    "decisions of ask %s not read on attach: %s", ask.requirement_id, failed
                )
        return settled

    async def read(self, ask: DocChainAsk) -> str:
        if ask.slug is None or ask.version_n is None:
            return "not published yet"
        if ask.settled is not None:
            return "settled before"
        decisions = await self._client.decisions(ask.slug)
        version = await self._client.version(ask.slug, ask.version_n)
        found = verdict(ask, decisions, version, int(self._clock()))
        if found.how == "wait":
            return f"waits: {found.reason}"
        approve = found.how == "approve"
        if approve and SignedApproval.needed(ask):
            refused = await self._signed.refusal(ask, decisions, await self._client.chain(ask.slug))
            if refused is not None:
                logger.warning(
                    "ask %s: DocChain's approval is not acted on: %s", ask.requirement_id, refused
                )
                await self._store.refused(ask.requirement_id, refused)
                return f"waits: {refused}"
        how = APPROVE if approve else DECLINE
        if not await self._store.settle(ask.requirement_id, how):
            return "settled before"
        try:
            waited = await self._settle(ask.session_id, ask.requirement_id, approve, found.reason)
        except BaseException:
            # Not continued: the next item or window attach reads it again.
            await self._store.unsettle(ask.requirement_id, how)
            raise
        logger.info(
            "ask %s %s from DocChain (%s)%s",
            ask.requirement_id,
            "approved" if approve else "declined",
            found.reason,
            "" if waited else "; nothing waited on it any more",
        )
        return f"settled: {found.how}"


class DocChainDecisionEvents:
    """The inbox's event handler: ``approval_decided`` here, any other event to the extensions."""

    def __init__(
        self, intake: Callable[[], DecisionIntake | None], extensions: HandEvent | None
    ) -> None:
        self._intake = intake
        self._extensions = extensions

    async def __call__(self, item: ServiceEvent) -> EventHandling:
        intake = self._intake()
        if (
            item.extension_id == DOCCHAIN_EXTENSION
            and item.type == APPROVAL_DECIDED
            and intake is not None
        ):
            try:
                what = await intake.on_item(dict(item.payload))
            except (DocChainUnavailable, DocChainRefused) as failed:
                return EventHandling(handled=False, reason=f"DocChain could not be read: {failed}")
            except DeviceKeysUnavailable as failed:
                return EventHandling(
                    handled=False, reason=f"the approver's phone keys could not be read: {failed}"
                )
            logger.info("approval_decided %s: %s", item.event_id, what)
            return EventHandling(handled=True)
        if self._extensions is None:
            return EventHandling(handled=False, reason="this igni hands events to no extension")
        return await self._extensions(item)


__all__ = [
    "APPROVAL_DECIDED",
    "DOCCHAIN_EXTENSION",
    "DecisionIntake",
    "DocChainDecisionEvents",
    "Settle",
]
