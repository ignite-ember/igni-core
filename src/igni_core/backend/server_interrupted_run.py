"""Home for :class:`InterruptedRunSummaryBuilder`.

Detects, at startup, whether the previous launch stopped mid-run and
turns what it finds into an :class:`InterruptedRunSummary`.

Two kinds of interruption leave two kinds of evidence:

1. **Stamped** — the cancel and error paths in :class:`RunController`
   stamp the pending row with ``interrupted_at`` (and the error, if
   any). ``alist_interrupted`` returns these rows; they are the
   authoritative record and short-circuit everything else.
2. **Unstamped** — a hard crash (kill, power loss, OOM) runs no
   cancel or error path, so nothing is stamped. What remains is a
   still-``pending`` row and, when Agno got far enough to write the
   session, a last run left at ``RunStatus.running``. This is not a
   compatibility path: it is the only trace a hard crash leaves.

:class:`InterruptedRunEvidence` holds whichever evidence was found
and renders the recap from it, so the prose is assembled in one place.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from agno.run.base import HISTORY_SKIP_STATUSES, RunStatus
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import SQLAlchemyError

from igni_core.backend.schemas_lifecycle import (
    AgnoRunSnapshot,
    InterruptedRunSummary,
)
from igni_core.core.approvals.declined import declined_note
from igni_core.core.session.pending_messages import (
    InterruptedMessage,
    PendingMessage,
)
from igni_core.core.session.persistence.run_history import RunHistory

if TYPE_CHECKING:
    from igni_core.core.session import Session
    from igni_core.core.session.pending_messages import PendingMessageStore

logger = logging.getLogger(__name__)

# What reading Agno's session can raise. The bundled Agno re-raises every
# storage error rather than returning None: ValueError when its db is not
# initialised (and JSONDecodeError / pydantic ValidationError, both
# ValueError subclasses, from a half-written row), KeyError / TypeError
# when a row deserialises into the wrong shape, SQLAlchemyError for a
# locked or corrupt database file. A hard crash is exactly what leaves
# such a row, so none of these may block startup.
AGNO_SESSION_READ_ERRORS: tuple[type[Exception], ...] = (
    ValueError,
    KeyError,
    TypeError,
    SQLAlchemyError,
)


async def all_runs(session: Session) -> list[Any]:
    """The chat's runs, whichever status they carry."""
    try:
        agno_session = await session.main_team.aget_session(session_id=session.session_id)
    except AGNO_SESSION_READ_ERRORS as exc:
        logger.warning("interrupted-run: Agno session unavailable: %s", exc)
        return []
    return list(getattr(agno_session, "runs", None) or [])


async def visible_runs(session: Session) -> list[Any]:
    """The chat's runs Agno puts in the history it shows the model."""
    runs = await all_runs(session)
    return [run for run in runs if getattr(run, "status", None) not in HISTORY_SKIP_STATUSES]


def turn_is_shown(run: Any, row: InterruptedMessage) -> bool:
    """Whether ``run`` answered ``row``'s message: started with it, no earlier than it."""
    run_input = getattr(run, "input", None)
    if run_input is None or getattr(run, "created_at", 0) < row.received_at:
        return False
    return row.text in run_input.input_content_string()


def run_of_turn(runs: list[Any], row: InterruptedMessage) -> Any | None:
    """The run that answered ``row``'s message, whatever its status."""
    for run in runs:
        if turn_is_shown(run, row):
            return run
    return None


class InterruptedRunEvidence(BaseModel):
    """What startup found about an interrupted previous run.

    ``asked`` are the user messages the interrupted run was answering
    (stamped rows when there are any, otherwise the unstamped pending
    rows). ``error`` is the recorded failure of an ``errored`` stamped
    row. ``snapshot`` is Agno's still-running last run, probed only on
    the unstamped path.
    """

    model_config = ConfigDict(frozen=True)

    asked: list[PendingMessage | InterruptedMessage] = Field(default_factory=list)
    error: str | None = None
    snapshot: AgnoRunSnapshot | None = None
    stamped: bool = False

    @classmethod
    def from_stamped(cls, rows: list[InterruptedMessage]) -> InterruptedRunEvidence:
        error = next(
            (r.last_error for r in rows if r.interrupted_reason == "errored" and r.last_error),
            None,
        )
        return cls(asked=list(rows), error=error, stamped=True)

    @property
    def found(self) -> bool:
        return bool(self.asked) or self.snapshot is not None

    def recap(self) -> str:
        parts = ["Previous run was interrupted before completion."]
        if len(self.asked) == 1:
            parts.append(f"The user had asked: {self.asked[0].text!r}.")
        elif self.asked:
            questions = "; ".join(m.text for m in self.asked)
            parts.append(f"The user had pending question(s): {questions!r}.")
        if self.error:
            parts.append(f"Reason: {self.error!r}.")
        if self.snapshot is not None:
            if self.snapshot.tool_names:
                parts.append(f"Tool calls completed: {', '.join(self.snapshot.tool_names)}.")
            if self.snapshot.content_preview.strip():
                parts.append(f"Partial response so far: {self.snapshot.content_preview!r}.")
        return " ".join(parts)

    def summary(self) -> InterruptedRunSummary:
        # The closing instruction is chosen at delivery, not here — see
        # ``InterruptedRunSummary.render``. This runs at startup, where the
        # only honest thing to say is what happened.
        return InterruptedRunSummary(
            recap=self.recap(),
            pending_ids_to_drop=[m.message_id for m in self.asked],
        )


class InterruptedRunSummaryBuilder:
    """Assemble an :class:`InterruptedRunSummary` from the pending-message
    store and Agno's session.

    One instance per :class:`LifecycleController`. Owns the store
    queries and the Agno probe; the prose lives on
    :class:`InterruptedRunEvidence`.
    """

    def __init__(
        self,
        session: Session,
        pending_store: PendingMessageStore | None,
    ) -> None:
        self._session = session
        self._pending_store = pending_store

    async def build(self) -> InterruptedRunSummary | None:
        """Return a summary if the previous run was interrupted, else
        ``None`` (clean shutdown).

        A storage failure while probing is logged and treated as "no
        evidence" — a broken detection must not block startup.
        """
        evidence = await self._collect()
        if not evidence.found:
            return None
        logger.info(
            "detected interrupted previous run (stamped=%s, rows=%d, agno_run=%s); "
            "summary will be injected on next user message",
            evidence.stamped,
            len(evidence.asked),
            evidence.snapshot.run_id if evidence.snapshot is not None else None,
        )
        return evidence.summary()

    async def _collect(self) -> InterruptedRunEvidence:
        stamped = await self._interrupted_rows()
        if stamped:
            await self._close_the_runs_of(stamped)
            # A turn the conversation already holds is not interrupted: it is
            # there, and the recap would name it twice.
            shown = await visible_runs(self._session)
            unseen = [row for row in stamped if not any(turn_is_shown(run, row) for run in shown)]
            if self._pending_store is not None:
                for row in stamped:
                    if row not in unseen:
                        await self._pending_store.adiscard(row.message_id)
            if unseen:
                return InterruptedRunEvidence.from_stamped(unseen)
        return InterruptedRunEvidence(
            asked=list(await self._pending_rows()),
            snapshot=await self._running_agno_run(),
        )

    async def _running_agno_run(self) -> AgnoRunSnapshot | None:
        """Agno's last run, if it was left at ``RunStatus.running``."""
        try:
            agno_session = await self._session.main_team.aget_session(
                session_id=self._session.session_id,
            )
        except AGNO_SESSION_READ_ERRORS as exc:
            logger.warning("interrupted-run: Agno session unavailable: %s", exc)
            return None
        runs = getattr(agno_session, "runs", None) or []
        if not runs or getattr(runs[-1], "status", None) != RunStatus.running:
            return None
        return AgnoRunSnapshot.from_agno_run(runs[-1])

    async def _close_the_runs_of(self, rows: list[InterruptedMessage]) -> None:
        """Close the runs the stamped rows name, so their turns stay in the history.

        A turn the person stopped, or whose model call failed, is left out of
        the history Agno builds — its status is ``cancelled``, ``paused`` or
        ``error`` — so the recap named it and quoted its request back at the
        model, which took the request up again instead of answering the next
        message. Closing the run keeps the turn in the conversation, the way
        an abandoned pause is kept, and the recap has nothing to name.
        """
        db = self._session.main_team.db
        if db is None or not rows:
            return
        runs = await all_runs(self._session)
        history = RunHistory(db)
        role = getattr(self._session.main_team.model, "tool_message_role", "tool")
        for row in rows:
            run = run_of_turn(runs, row)
            run_id = getattr(run, "run_id", None)
            if not run_id:
                continue
            try:
                await history.close_unfinished(
                    self._session.session_id, run_id, declined_note, tool_role=role
                )
            except Exception as exc:  # noqa: BLE001 — the recap still goes out
                logger.warning("The unfinished run %s stays out of the history: %s", run_id, exc)

    async def _interrupted_rows(self) -> list[InterruptedMessage]:
        if self._pending_store is None:
            return []
        try:
            return await self._pending_store.alist_interrupted(self._session.session_id)
        except SQLAlchemyError as exc:
            logger.warning("interrupted-run: reading stamped rows failed: %s", exc)
            return []

    async def _pending_rows(self) -> list[PendingMessage]:
        if self._pending_store is None:
            return []
        try:
            return await self._pending_store.alist_pending(self._session.session_id)
        except SQLAlchemyError as exc:
            logger.warning("interrupted-run: reading pending rows failed: %s", exc)
            return []
