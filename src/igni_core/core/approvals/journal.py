"""Approvals waiting on the person, written as they happen.

An approval used to live only in the backend's memory — the main
agent's paused requirements in ``PendingRequirementsStore``, a
sub-agent's in ``SubAgentHITLCoordinator`` — so a backend that
restarted while a dialog was open lost the question: the window kept
showing it, and answering it said "Unknown requirement". In the cloud a
producer's VM is a cache that can be lost at any time (``docs/CLOUD.md``
section 9), which makes that the common case rather than a rare one.

:class:`ApprovalJournal` keeps one row per approval in the project's
database (the desktop's ``state.db``, the shared PostgreSQL database in
the cloud, scoped like every other row): the Agno requirement as Agno
serialises it, and the request the window was shown. A row is written
when the approval is raised and deleted when it is answered or its run
ends; a backend that starts reads them back, so the approval is shown
again and can be answered.

The requirements the permission policy decided by itself while others
in the same pause waited on the person (``auto_resolved``) are kept
too: the run cannot be resumed without them.

A sub-agent's approval has more to keep, in the journal's
:attr:`~ApprovalJournal.spawns` (:mod:`.spawn_links`) and
:attr:`~ApprovalJournal.turns` (:mod:`.turn_results`).
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from pathlib import Path

from agno.models.response import ToolExecution
from agno.run.requirement import RunRequirement
from pydantic import ValidationError
from sqlalchemy import ColumnElement, delete, func, select, update
from sqlalchemy.orm import Session

from igni_core.core.approvals.ask_stamp import AskStamp
from igni_core.core.approvals.events import ApprovalChange, ApprovalState, approval_events
from igni_core.core.approvals.journal_table import JournalTable, JournalWrite
from igni_core.core.approvals.records import ApprovalOrigin, ExpiredAsk, StoredApproval
from igni_core.core.approvals.spawn_links import SpawnLinks
from igni_core.core.approvals.tables import WaitingApprovalModel
from igni_core.core.approvals.turn_results import TurnResults
from igni_core.core.db.database import Database
from igni_core.protocol import messages as msg

logger = logging.getLogger(__name__)


class ApprovalJournal(JournalTable):
    """The ``waiting_approvals`` table of one project's database, with
    the sub-agent runs (:attr:`spawns`) and call results (:attr:`turns`)
    kept beside it.

    Every write is best-effort (:class:`JournalWrite`): a failed one is
    logged and the approval still works in memory — it just would not
    survive a restart.
    """

    def __init__(self, db: Database | str | Path) -> None:
        super().__init__(Database.of(db))
        self.spawns = SpawnLinks(self._db)
        self.turns = TurnResults(self._db)

    async def record(
        self,
        *,
        requirement_id: str,
        session_id: str,
        run_id: str | None,
        origin: ApprovalOrigin,
        requirement: RunRequirement,
        request: msg.HITLRequest | None = None,
    ) -> JournalWrite:
        serialised = json.dumps(requirement.to_dict(), default=str)
        stamp = AskStamp.of_request(request) if request is not None else None

        def change(session: Session) -> None:
            session.execute(
                delete(WaitingApprovalModel).where(
                    self._db.scope.where(WaitingApprovalModel),
                    WaitingApprovalModel.requirement_id == requirement_id,
                )
            )
            session.add(
                WaitingApprovalModel(
                    **self._db.scope.stamp(),
                    requirement_id=requirement_id,
                    session_id=session_id,
                    run_id=run_id or "",
                    origin=origin.value,
                    requirement=serialised,
                    request=request.model_dump_json() if request is not None else "",
                    created_at=int(time.time()),
                    tier=stamp.tier if stamp is not None else None,
                    policy_etag=stamp.policy_etag if stamp is not None else None,
                    action_digest=(stamp.action_digest or None) if stamp is not None else None,
                    nonce=(stamp.nonce or None) if stamp is not None else None,
                    signed_from_tier=stamp.signed_from_tier if stamp is not None else None,
                    expires_at=stamp.expires_at if stamp is not None else None,
                )
            )

        written = await self._write_async(f"record {requirement_id}", change)
        if origin.asks_a_person:
            approval_events.announce(
                ApprovalChange(
                    session_id=session_id,
                    requirement_id=requirement_id,
                    run_id=run_id or "",
                    state=ApprovalState.WAITING,
                    origin=origin.value,
                    tool_name=request.tool_name if request is not None else "",
                )
            )
        return written

    async def record_continuing(self, *, session_id: str, run_id: str) -> JournalWrite:
        """The main agent's run ``run_id`` is being continued after its
        approvals were answered — until :meth:`forget_continuing`."""
        return await self.record(
            requirement_id=f"continuing-{run_id}",
            session_id=session_id,
            run_id=run_id,
            origin=ApprovalOrigin.CONTINUING,
            requirement=RunRequirement(tool_execution=ToolExecution(tool_name="continue")),
        )

    async def forget_continuing(self, run_id: str) -> JournalWrite:
        return await self.forget(f"continuing-{run_id}")

    async def record_auto_resolved(
        self, *, session_id: str, run_id: str, requirement: RunRequirement
    ) -> JournalWrite:
        return await self.record(
            requirement_id=f"auto-{uuid.uuid4().hex[:12]}",
            session_id=session_id,
            run_id=run_id,
            origin=ApprovalOrigin.AUTO_RESOLVED,
            requirement=requirement,
        )

    async def update_request(self, requirement_id: str, request: msg.HITLRequest) -> JournalWrite:
        """What the window is shown changed (a better explanation).

        The row's stamp stays as the ask was raised: read back, it is laid
        over whatever the new request says (:meth:`_stamped`).
        """
        return await self._write_async(
            f"update {requirement_id}",
            lambda session: session.execute(
                update(WaitingApprovalModel)
                .where(
                    self._db.scope.where(WaitingApprovalModel),
                    WaitingApprovalModel.requirement_id == requirement_id,
                )
                .values(request=request.model_dump_json())
            ),
        )

    async def forget(self, requirement_id: str) -> JournalWrite:
        """Answered: the approval is no longer waiting."""
        return await self._delete(WaitingApprovalModel.requirement_id == requirement_id)

    async def forget_run(
        self, run_id: str, *, origin: ApprovalOrigin | None = None
    ) -> JournalWrite:
        """The run ended or resumed: nothing of it is waiting any more."""
        if origin is None:
            return await self._delete(WaitingApprovalModel.run_id == run_id)
        return await self._delete(
            WaitingApprovalModel.run_id == run_id,
            WaitingApprovalModel.origin == origin.value,
        )

    def waiting(self, session_id: str) -> list[StoredApproval]:
        """Everything the session's approvals were, oldest first."""
        rows: list[WaitingApprovalModel] = self._read(
            f"read for {session_id}",
            lambda session: list(
                session.scalars(
                    select(WaitingApprovalModel)
                    .where(
                        self._db.scope.where(WaitingApprovalModel),
                        WaitingApprovalModel.session_id == session_id,
                    )
                    .order_by(WaitingApprovalModel.created_at, WaitingApprovalModel.requirement_id)
                ).all()
            ),
            [],
        )
        return [stored for row in rows if (stored := self._stored(row)) is not None]

    def waiting_sessions(self) -> set[str]:
        """The sessions that have an approval waiting on the person.

        One query over the whole table, so a session that is not loaded
        right now still says it is waiting: the row is written when the
        approval is raised and deleted when it is answered, whichever
        backend raised it — so the answer survives a restart, which is
        what a person opening the session list after a crash needs.

        Only the rows that ask a person count. ``auto_resolved`` and
        ``continuing`` are kept for a run's resume, not for a person,
        and a session holding only those is not waiting on anybody.
        """
        origins = [origin.value for origin in ApprovalOrigin if origin.asks_a_person]
        rows: list[str] = self._read(
            "read the waiting sessions",
            lambda session: list(
                session.scalars(
                    select(WaitingApprovalModel.session_id)
                    .where(
                        self._db.scope.where(WaitingApprovalModel),
                        WaitingApprovalModel.origin.in_(origins),
                    )
                    .distinct()
                ).all()
            ),
            [],
        )
        return set(rows)

    def expired(self, now: int) -> list[ExpiredAsk]:
        """Every ask waiting on a person whose ``expires_at`` is ``now`` or before, in any session, oldest first."""
        origins = [origin.value for origin in ApprovalOrigin if origin.asks_a_person]
        rows: list[tuple[str, str, str]] = self._read(
            "read the expired asks",
            lambda session: [
                (row.session_id, row.requirement_id, row.origin)
                for row in session.execute(
                    select(
                        WaitingApprovalModel.session_id,
                        WaitingApprovalModel.requirement_id,
                        WaitingApprovalModel.origin,
                    )
                    .where(
                        self._db.scope.where(WaitingApprovalModel),
                        WaitingApprovalModel.origin.in_(origins),
                        WaitingApprovalModel.expires_at.is_not(None),
                        WaitingApprovalModel.expires_at <= now,
                    )
                    .order_by(WaitingApprovalModel.expires_at, WaitingApprovalModel.requirement_id)
                ).all()
            ],
            [],
        )
        return [
            ExpiredAsk(session_id=session_id, requirement_id=requirement_id, origin=origin)
            for session_id, requirement_id, origin in rows
        ]

    def next_expiry(self, after: int) -> int | None:
        """The soonest ``expires_at`` later than ``after`` of an ask waiting on a person; none without one."""
        origins = [origin.value for origin in ApprovalOrigin if origin.asks_a_person]
        found: int | None = self._read(
            "read the next expiry",
            lambda session: session.scalar(
                select(func.min(WaitingApprovalModel.expires_at)).where(
                    self._db.scope.where(WaitingApprovalModel),
                    WaitingApprovalModel.origin.in_(origins),
                    WaitingApprovalModel.expires_at > after,
                )
            ),
            None,
        )
        return int(found) if found is not None else None

    async def _delete(self, *conditions: ColumnElement[bool]) -> JournalWrite:
        mine = (self._db.scope.where(WaitingApprovalModel), *conditions)
        gone: list[tuple[str, str, str, str]] = []

        def change(session: Session) -> None:
            gone.extend(
                session.execute(
                    select(
                        WaitingApprovalModel.requirement_id,
                        WaitingApprovalModel.session_id,
                        WaitingApprovalModel.run_id,
                        WaitingApprovalModel.origin,
                    ).where(*mine)
                ).all()
            )
            session.execute(delete(WaitingApprovalModel).where(*mine))

        written = await self._write_async("delete", change)
        if not written.ok:
            return written
        asks_a_person = {o.value for o in ApprovalOrigin if o.asks_a_person}
        for requirement_id, session_id, run_id, origin in gone:
            if origin not in asks_a_person:
                continue
            approval_events.announce(
                ApprovalChange(
                    session_id=session_id,
                    requirement_id=requirement_id,
                    run_id=run_id,
                    state=ApprovalState.RESOLVED,
                    origin=origin,
                )
            )
        return written

    @staticmethod
    def _stamped(row: WaitingApprovalModel, request: msg.HITLRequest) -> msg.HITLRequest:
        """``request`` carrying the stamp ``row`` kept, where it kept one.

        The columns are what the ask was raised with; a row from before them
        leaves the request as its JSON says.
        """
        return AskStamp(
            tier=row.tier if row.tier is not None else request.tier,
            policy_etag=row.policy_etag if row.policy_etag is not None else request.policy_etag,
            action_digest=row.action_digest or request.action_digest,
            nonce=row.nonce or request.nonce,
            signed_from_tier=(
                row.signed_from_tier
                if row.signed_from_tier is not None
                else request.signed_from_tier
            ),
            expires_at=row.expires_at if row.expires_at is not None else request.expires_at,
        ).on(request)

    @staticmethod
    def _stored(row: WaitingApprovalModel) -> StoredApproval | None:
        try:
            requirement = RunRequirement.from_dict(json.loads(row.requirement))
            request = (
                ApprovalJournal._stamped(row, msg.HITLRequest.model_validate_json(row.request))
                if row.request
                else None
            )
            origin = ApprovalOrigin(row.origin)
        except (ValueError, KeyError, TypeError, AttributeError, ValidationError) as exc:
            logger.warning("approval journal: unreadable row %s: %s", row.requirement_id, exc)
            return None
        return StoredApproval(
            requirement_id=row.requirement_id,
            session_id=row.session_id,
            run_id=row.run_id,
            origin=origin,
            requirement=requirement,
            request=request,
            agent_path=list(request.agent_path) if request is not None else [],
        )


__all__ = ["ApprovalJournal"]
