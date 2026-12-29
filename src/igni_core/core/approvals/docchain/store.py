"""The ``docchain_asks`` table, read and written in the project's scope."""

from __future__ import annotations

import time
from collections.abc import Callable

from pydantic import BaseModel
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from igni_core.core.approvals.docchain.documents import AskDocument
from igni_core.core.approvals.docchain.table import DocChainAskModel
from igni_core.core.approvals.journal_table import JournalTable
from igni_core.core.db.database import Database

#: The first retry waits this long, each next twice as long, at most :data:`MAX_BACKOFF`.
FIRST_BACKOFF = 10
MAX_BACKOFF = 15 * 60
#: How an ask was settled (``docchain_asks.settled``): a decision read from
#: DocChain approved or declined it, or igni stopped waiting because it
#: expired first (CORE-7).
APPROVE = "approve"
DECLINE = "decline"
EXPIRED = "expired"


class DocChainAsk(BaseModel):
    """One row, as the publisher and the intake read it."""

    requirement_id: str
    session_id: str
    run_id: str
    document: AskDocument
    action_digest: str
    nonce: str
    expires_at: int
    slug: str | None
    version_n: int | None
    attempts: int
    settled: str | None
    refused: str | None
    outcome: str | None
    started_at: int | None
    ended_at: int | None
    result_state: str | None

    @classmethod
    def of(cls, row: DocChainAskModel) -> DocChainAsk:
        return cls(
            requirement_id=row.requirement_id,
            session_id=row.session_id,
            run_id=row.run_id,
            document=AskDocument.model_validate_json(row.document),
            action_digest=row.action_digest,
            nonce=row.nonce,
            expires_at=row.expires_at,
            slug=row.slug,
            version_n=row.version_n,
            attempts=row.attempts,
            settled=row.settled,
            refused=row.refused,
            outcome=row.outcome,
            started_at=row.started_at,
            ended_at=row.ended_at,
            result_state=row.result_state,
        )


def backoff(attempts: int) -> int:
    return int(min(MAX_BACKOFF, FIRST_BACKOFF * 2 ** max(attempts - 1, 0)))


class DocChainAsks(JournalTable):
    def __init__(self, db: Database, *, clock: Callable[[], float] = time.time) -> None:
        super().__init__(db)
        self._clock = clock

    def _now(self) -> int:
        return int(self._clock())

    async def record(self, ask: AskDocument, *, session_id: str, run_id: str) -> bool:
        """Keep ``ask`` to publish; a second record of the same ask changes nothing."""
        binding = ask.binding
        now = self._now()

        def change(session: Session) -> None:
            if session.get(DocChainAskModel, self._key(binding.requirement_id)) is not None:
                return
            session.add(
                DocChainAskModel(
                    **self._db.scope.stamp(),
                    requirement_id=binding.requirement_id,
                    session_id=session_id,
                    run_id=run_id,
                    document=ask.model_dump_json(),
                    action_digest=binding.action_digest,
                    nonce=binding.nonce,
                    expires_at=binding.expires_at,
                    created_at=now,
                    attempts=0,
                    next_attempt_at=0,
                )
            )

        return (await self._write_async(f"keep ask {binding.requirement_id}", change)).ok

    def _key(self, requirement_id: str) -> dict[str, str]:
        return {**self._db.scope.stamp(), "requirement_id": requirement_id}

    def _rows(self, what: str, *conditions: object) -> list[DocChainAsk]:
        rows: list[DocChainAskModel] = self._read(
            what,
            lambda session: list(
                session.scalars(
                    select(DocChainAskModel)
                    .where(self._db.scope.where(DocChainAskModel), *conditions)  # type: ignore[arg-type]
                    .order_by(DocChainAskModel.created_at, DocChainAskModel.requirement_id)
                ).all()
            ),
            [],
        )
        return [DocChainAsk.of(row) for row in rows]

    def get(self, requirement_id: str) -> DocChainAsk | None:
        found = self._rows("read ask", DocChainAskModel.requirement_id == requirement_id)
        return found[0] if found else None

    def by_slug(self, slug: str) -> DocChainAsk | None:
        found = self._rows("read ask by slug", DocChainAskModel.slug == slug)
        return found[0] if found else None

    def unpublished(self) -> list[DocChainAsk]:
        """Asks to publish now: never published, not settled (one that expired first is not sent), and not waiting out a backoff."""
        return self._rows(
            "read asks to publish",
            DocChainAskModel.version_n.is_(None),
            DocChainAskModel.settled.is_(None),
            DocChainAskModel.next_attempt_at <= self._now(),
        )

    def waiting_in(self, session_id: str) -> list[DocChainAsk]:
        """Published asks of ``session_id`` that DocChain has not settled yet."""
        return self._rows(
            "read waiting asks",
            DocChainAskModel.session_id == session_id,
            DocChainAskModel.version_n.is_not(None),
            DocChainAskModel.settled.is_(None),
        )

    def results_due(self) -> list[DocChainAsk]:
        """Calls that ran, whose result is not in DocChain yet, and not waiting out a backoff."""
        return self._rows(
            "read results to publish",
            DocChainAskModel.outcome.is_not(None),
            DocChainAskModel.result_state.is_(None),
            DocChainAskModel.next_attempt_at <= self._now(),
        )

    async def published(self, requirement_id: str, *, slug: str, n: int) -> None:
        await self._set(
            requirement_id, "mark published", slug=slug, version_n=n, attempts=0, next_attempt_at=0
        )

    async def failed(self, requirement_id: str, attempts: int) -> None:
        """Another attempt failed: the next waits longer."""
        await self._set(
            requirement_id,
            "mark a failed attempt",
            attempts=attempts + 1,
            next_attempt_at=self._now() + backoff(attempts + 1),
        )

    async def settle(self, requirement_id: str, how: str) -> bool:
        """Settle it ``how`` unless something settled it first; whether this did."""
        settled = False

        def change(session: Session) -> None:
            nonlocal settled
            result = session.execute(
                update(DocChainAskModel)
                .where(
                    self._db.scope.where(DocChainAskModel),
                    DocChainAskModel.requirement_id == requirement_id,
                    DocChainAskModel.settled.is_(None),
                )
                .values(settled=how)
            )
            settled = bool(getattr(result, "rowcount", 0))

        await self._write_async(f"settle {requirement_id}", change)
        return settled

    async def unsettle(self, requirement_id: str, how: str) -> None:
        """Take back this igni's ``settle`` ``how``: the run could not be continued, so the decision is read again."""

        def change(session: Session) -> None:
            session.execute(
                update(DocChainAskModel)
                .where(
                    self._db.scope.where(DocChainAskModel),
                    DocChainAskModel.requirement_id == requirement_id,
                    DocChainAskModel.settled == how,
                )
                .values(settled=None)
            )

        await self._write_async(f"unsettle {requirement_id}", change)

    async def ran(
        self, requirement_id: str, *, outcome: str, started_at: int, ended_at: int
    ) -> None:
        await self._set(
            requirement_id,
            "record what came of the call",
            outcome=outcome,
            started_at=started_at,
            ended_at=ended_at,
            attempts=0,
            next_attempt_at=0,
        )

    async def refused(self, requirement_id: str, why: str) -> None:
        """Keep why an approval read from DocChain was not acted on; the ask waits on."""
        await self._set(requirement_id, "record why an approval was refused", refused=why[:1000])

    async def result_done(self, requirement_id: str, state: str) -> None:
        await self._set(requirement_id, "mark the result", result_state=state[:500])

    async def _set(self, requirement_id: str, what: str, **values: object) -> None:
        def change(session: Session) -> None:
            session.execute(
                update(DocChainAskModel)
                .where(
                    self._db.scope.where(DocChainAskModel),
                    DocChainAskModel.requirement_id == requirement_id,
                )
                .values(**values)
            )

        await self._write_async(f"{what} for {requirement_id}", change)


__all__ = ["APPROVE", "DECLINE", "EXPIRED", "DocChainAsk", "DocChainAsks", "backoff"]
