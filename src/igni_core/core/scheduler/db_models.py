"""SQLAlchemy ORM model for the scheduler tasks table.

Kept separate from ``models.py`` (Pydantic domain types) so importing
the domain models doesn't drag in SQLAlchemy. Alembic env imports this
module to register the table on ``Base.metadata``.

The row also owns the mapping in both directions —
:meth:`ScheduledTaskModel.from_task` and :meth:`ScheduledTaskModel.to_task`
— because the row knows its own columns and the format they hold. The
store that queries the table stays free of the conversion.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import DateTime, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from igni_core.core.db.base import Base
from igni_core.core.db.content import SealableString, SealableText
from igni_core.core.db.scope import ScopedColumns
from igni_core.core.scheduler.cron import CronSchedule
from igni_core.core.scheduler.models import ScheduledTask, TaskStatus
from igni_core.core.scheduler.recurrence import Recurrence
from igni_core.core.scheduler.run_mode import TaskRunMode
from igni_core.core.scheduler.task_zone import TaskTimeZone

logger = logging.getLogger(__name__)


class ScheduledTaskModel(ScopedColumns, Base):
    __tablename__ = "scheduler_tasks"
    __table_args__ = (Index("ix_scheduler_tasks_scope", "org", "producer", "project"),)

    id: Mapped[str] = mapped_column(String, primary_key=True)
    description: Mapped[str] = mapped_column(SealableText, nullable=False)
    scheduled_at: Mapped[datetime] = mapped_column(DateTime(timezone=False), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=False), nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False, server_default="pending")
    result: Mapped[str] = mapped_column(SealableText, nullable=False, server_default="")
    error: Mapped[str] = mapped_column(SealableText, nullable=False, server_default="")
    recurrence: Mapped[str] = mapped_column(SealableText, nullable=False, server_default="")
    series_id: Mapped[str] = mapped_column(String, nullable=False, server_default="")
    permission_mode: Mapped[str] = mapped_column(String, nullable=False, server_default="default")
    time_zone: Mapped[str] = mapped_column(String, nullable=False, server_default="")
    #: ``scheduled_at`` read in ``time_zone``, as naive UTC: what the poller compares.
    due_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=False), nullable=False, default=lambda ctx: _due_at_of(ctx)
    )
    workflow: Mapped[str] = mapped_column(SealableString, nullable=False, server_default="")
    #: The workflow's input, as JSON.
    workflow_args: Mapped[str] = mapped_column(SealableText, nullable=False, server_default="{}")
    retries: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    retry_of: Mapped[str] = mapped_column(String, nullable=False, server_default="")
    #: The only secrets the task's runs get, as a JSON list; null for all.
    secrets: Mapped[str | None] = mapped_column(SealableText, nullable=True)

    # ── Mapping ───────────────────────────────────────────────────

    @classmethod
    def from_task(cls, task: ScheduledTask) -> ScheduledTaskModel:
        """The row that holds ``task``.

        The scope columns are left to the writer — it stamps the row
        with the scope it writes in.
        """
        return cls(
            id=task.id,
            description=task.description,
            scheduled_at=task.scheduled_at,
            created_at=task.created_at,
            status=task.status.value,
            result=task.result,
            error=task.error,
            recurrence=task.recurrence,
            series_id=task.series_id,
            permission_mode=task.permission_mode.value,
            time_zone=task.time_zone,
            due_at=task.due.astimezone(UTC).replace(tzinfo=None),
            workflow=task.workflow,
            workflow_args=json.dumps(task.workflow_args),
            retries=task.retries,
            attempt=task.attempt,
            retry_of=task.retry_of,
            secrets=None if task.secrets is None else json.dumps(task.secrets),
        )

    def to_task(self) -> ScheduledTask | None:
        """The task this row holds, or ``None`` when the row can't be read.

        A row the domain refuses outright (an unknown status, say) has
        no task to give: it is logged and read as ``None``, so the
        caller's poll loop keeps running.
        """
        recurrence = self._readable_recurrence()
        try:
            return ScheduledTask(
                id=self.id,
                description=self.description,
                scheduled_at=self.scheduled_at,
                created_at=self.created_at,
                status=TaskStatus(self.status),
                result=self.result or "",
                error=self.error or "",
                recurrence=recurrence,
                series_id=self.series_id or "",
                permission_mode=self._readable_mode(),
                time_zone=self.time_zone or "",
                due_at=self.due_at.replace(tzinfo=UTC) if self.due_at else None,
                workflow=self.workflow or "",
                workflow_args=json.loads(self.workflow_args or "{}"),
                retries=self.retries or 0,
                attempt=self.attempt or 0,
                retry_of=self.retry_of or "",
                secrets=None if self.secrets is None else json.loads(self.secrets),
            )
        except ValueError as exc:
            logger.warning("Skipping unreadable scheduler row %s: %s", self.id, exc)
            return None

    def _readable_mode(self) -> TaskRunMode:
        """The run mode this row holds; Ask for anything this build does not know."""
        try:
            return TaskRunMode(self.permission_mode)
        except ValueError:
            logger.warning(
                "Task %s holds an unknown run mode %r; reading it as Ask",
                self.id,
                self.permission_mode,
            )
            return TaskRunMode.ASK

    def _readable_recurrence(self) -> str:
        """The recurrence this row holds, or ``""`` when it holds none.

        The ``recurrence`` column holds the canonical form by contract:
        the store only ever writes what :class:`ScheduledTask` accepts.
        A row holding anything else is data this build does not
        recognise — written by an older version of igni, or corrupted —
        so the task is read as one-shot rather than guessed at. One
        such row costs its own repeat and nothing else.

        :meth:`~igni_core.core.scheduler.recurrence.Recurrence.from_canonical`
        answers ``None`` for an absurd amount (thousands of digits) as for
        any other text it cannot read, so it never raises out of the row
        read into the runner's poll loop, where the row would stay pending
        and due and abort every later poll the same way.
        """
        raw = self.recurrence or ""
        if not raw:
            return ""
        recognised = Recurrence.from_canonical(raw) is not None or (
            raw.startswith("cron ") and CronSchedule.parse(raw) is not None
        )
        if not recognised:
            logger.warning(
                "Task %s holds an unrecognised recurrence %r — reading it as one-shot",
                self.id,
                raw[:80],
            )
            return ""
        return raw


def _due_at_of(context: Any) -> datetime:
    """A row written without ``due_at``: its ``scheduled_at`` read in its zone."""
    params = context.get_current_parameters()
    zone = TaskTimeZone.named(params.get("time_zone") or "")
    return zone.to_utc(params["scheduled_at"]).replace(tzinfo=None)
