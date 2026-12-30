"""Publishing asks and results to DocChain, again until DocChain has them (CORE-3, CORE-5).

An ask is kept first (:class:`.store.DocChainAsks`) and published after, so
an ask raised while DocChain is down waits in the project's database and
goes when DocChain is back, with backoff between attempts. It appears once:
its ``doc_id`` is the ask's id, and a first version already written is taken
as written (:class:`.client.DocChainClient`).

Raised in a person's further space, an ask is recorded with igni server
between DocChain naming its document and its first version, so a decision on
it wakes the space (``ask_spaces.py``); igni server not told now fails the
attempt, tried again with the same backoff.

A result is published the same way once the approved call has run. When
DocChain refuses it — the ask was withdrawn or rejected meanwhile, and the
stop on red holds — the refusal is recorded and not tried again.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging

from igni_core.core.activity import background
from igni_core.core.approvals.docchain.ask_spaces import AskNotRecorded, AskSpaces
from igni_core.core.approvals.docchain.client import (
    DocChainClient,
    DocChainRefused,
    DocChainUnavailable,
)
from igni_core.core.approvals.docchain.documents import ResultDocument
from igni_core.core.approvals.docchain.store import DocChainAsk, DocChainAsks

logger = logging.getLogger(__name__)

#: How often the loop looks for work it was not told of.
INTERVAL_SECONDS = 15.0
PUBLISHED = "published"


class DocChainPublisher:
    def __init__(
        self, store: DocChainAsks, client: DocChainClient, spaces: AskSpaces | None = None
    ) -> None:
        self._store = store
        self._client = client
        self._spaces = spaces
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    def kick(self) -> None:
        """There is something to publish: do not wait for the next round."""
        self._wake.set()

    def start(self) -> None:
        if self._task is None:
            self._task = background.daemon(self._loop(), name="docchain-publisher")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _loop(self) -> None:
        while True:
            try:
                await self.publish_due()
            except Exception:  # noqa: BLE001 — the loop outlives any one round
                logger.exception("publishing to DocChain failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=INTERVAL_SECONDS)
            self._wake.clear()

    async def publish_due(self) -> int:
        """Every ask and result due now, each tried once; how many went."""
        sent = 0
        for ask in self._store.unpublished():
            sent += await self._ask(ask)
        for ask in self._store.results_due():
            sent += await self._result(ask)
        return sent

    async def _ask(self, ask: DocChainAsk) -> int:
        try:
            published = await self._client.publish_ask(
                ask.document, started=self._spaces.record if self._spaces is not None else None
            )
        except (DocChainUnavailable, AskNotRecorded) as down:
            logger.info("ask %s not published yet: %s", ask.requirement_id, down)
            await self._store.failed(ask.requirement_id, ask.attempts)
            return 0
        except DocChainRefused as refused:
            logger.warning("DocChain refused ask %s: %s", ask.requirement_id, refused)
            await self._store.failed(ask.requirement_id, ask.attempts)
            return 0
        await self._store.published(ask.requirement_id, slug=published.slug, n=published.n)
        return 1

    async def _result(self, ask: DocChainAsk) -> int:
        if ask.version_n is None or ask.outcome is None:
            return 0
        result = ResultDocument(
            project_id=ask.document.project_id,
            requirement_id=ask.requirement_id,
            ask_doc_id=ask.requirement_id,
            ask_n=ask.version_n,
            tool=ask.document.binding.tool,
            outcome=ask.outcome,
            started_at=ask.started_at or 0,
            ended_at=ask.ended_at or 0,
        )
        try:
            await self._client.publish_result(result, acting_for=ask.document.started_by)
        except DocChainUnavailable as down:
            logger.info("result of %s not published yet: %s", ask.requirement_id, down)
            await self._store.failed(ask.requirement_id, ask.attempts)
            return 0
        except DocChainRefused as refused:
            logger.warning("DocChain refused the result of %s: %s", ask.requirement_id, refused)
            await self._store.result_done(ask.requirement_id, f"refused: {refused}")
            return 0
        await self._store.result_done(ask.requirement_id, PUBLISHED)
        return 1


__all__ = ["DocChainPublisher", "PUBLISHED"]
