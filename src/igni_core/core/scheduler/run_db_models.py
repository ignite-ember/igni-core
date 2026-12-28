"""SQLAlchemy ORM row for one run of a scheduled task (``scheduler_runs``)."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime

from sqlalchemy import Boolean, DateTime, Index, Integer, String, false
from sqlalchemy.orm import Mapped, mapped_column

from igni_core.core.db.base import Base
from igni_core.core.db.content import SealableText
from igni_core.core.db.scope import ScopedColumns
from igni_core.core.scheduler.run_mode import TaskRunMode
from igni_core.core.scheduler.run_outcome import RunOutcome
from igni_core.core.scheduler.run_record import ScheduledRun

logger = logging.getLogger(__name__)


class ScheduledRunModel(ScopedColumns, Base):
    __tablename__ = "scheduler_runs"
    __table_args__ = (
        Index("ix_scheduler_runs_task", "org", "producer", "project", "task_id"),
        Index("ix_scheduler_runs_session", "session_id"),
    )

    run_id: Mapped[str] = mapped_column(String, primary_key=True)
    task_id: Mapped[str] = mapped_column(String, nullable=False)
    occurrence_id: Mapped[str] = mapped_column(String, nullable=False, server_default="")
    session_id: Mapped[str] = mapped_column(String, nullable=False)
    title: Mapped[str] = mapped_column(SealableText, nullable=False, server_default="")
    #: Naive UTC, as every instant in this table.
    fired_at: Mapped[datetime] = mapped_column(DateTime(timezone=False), nullable=False)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)
    outcome: Mapped[str] = mapped_column(String, nullable=False, server_default="running")
    detail: Mapped[str] = mapped_column(SealableText, nullable=False, server_default="")
    input_tokens: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    output_tokens: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    mode: Mapped[str] = mapped_column(String, nullable=False, server_default="default")
    effective_mode: Mapped[str] = mapped_column(String, nullable=False, server_default="")
    clamped: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=false())
    give_up_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=False), nullable=True)
    session_deleted: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=false())
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    retry_of: Mapped[str] = mapped_column(String, nullable=False, server_default="")
    workflow_run_id: Mapped[str] = mapped_column(String, nullable=False, server_default="")
    #: The names of the only secrets the run got, as a JSON list; null for all.
    secrets: Mapped[str | None] = mapped_column(SealableText, nullable=True)

    @classmethod
    def from_run(cls, run: ScheduledRun) -> ScheduledRunModel:
        """The row that holds ``run``; the writer stamps its scope."""
        row = cls(run_id=run.run_id)
        row.write(run)
        return row

    def write(self, run: ScheduledRun) -> None:
        """Hold ``run`` from now on."""
        self.task_id = run.task_id
        self.occurrence_id = run.occurrence_id
        self.session_id = run.session_id
        self.title = run.title
        self.fired_at = _naive_utc(run.fired_at)
        self.ended_at = _naive_utc(run.ended_at) if run.ended_at else None
        self.outcome = run.outcome.value
        self.detail = run.detail
        self.input_tokens = run.input_tokens
        self.output_tokens = run.output_tokens
        self.mode = run.mode.value
        self.effective_mode = run.effective_mode
        self.clamped = run.clamped
        self.give_up_at = _naive_utc(run.give_up_at) if run.give_up_at else None
        self.session_deleted = run.session_deleted
        self.attempt = run.attempt
        self.retry_of = run.retry_of
        self.workflow_run_id = run.workflow_run_id
        self.secrets = None if run.secrets is None else json.dumps(run.secrets)

    def to_run(self) -> ScheduledRun | None:
        """The run this row holds, or ``None`` when this build cannot read it."""
        try:
            return ScheduledRun(
                run_id=self.run_id,
                task_id=self.task_id,
                occurrence_id=self.occurrence_id or "",
                session_id=self.session_id,
                title=self.title or "",
                fired_at=self.fired_at.replace(tzinfo=UTC),
                ended_at=self.ended_at.replace(tzinfo=UTC) if self.ended_at else None,
                outcome=RunOutcome(self.outcome),
                detail=self.detail or "",
                input_tokens=self.input_tokens or 0,
                output_tokens=self.output_tokens or 0,
                mode=TaskRunMode(self.mode),
                effective_mode=self.effective_mode or "",
                clamped=bool(self.clamped),
                give_up_at=self.give_up_at.replace(tzinfo=UTC) if self.give_up_at else None,
                session_deleted=bool(self.session_deleted),
                attempt=self.attempt or 0,
                retry_of=self.retry_of or "",
                workflow_run_id=self.workflow_run_id or "",
                secrets=None if self.secrets is None else json.loads(self.secrets),
            )
        except ValueError as exc:
            logger.warning("Skipping unreadable scheduled run %s: %s", self.run_id, exc)
            return None


def _naive_utc(instant: datetime) -> datetime:
    """``instant`` as the naive UTC the table keeps."""
    if instant.tzinfo is None:
        return instant
    return instant.astimezone(UTC).replace(tzinfo=None)


__all__ = ["ScheduledRunModel"]
