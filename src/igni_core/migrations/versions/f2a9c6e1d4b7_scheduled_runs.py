"""each scheduled task keeps its mode, zone and series; every run is a line

Revision ID: f2a9c6e1d4b7
Revises: c8e4f2a6b9d1
Create Date: 2026-11-29 00:00:00.000000

A scheduled task now carries the run mode its runs start in (Ask, Auto or
Strict), the time zone its wall-clock time is read in, the series its
occurrences share, and that time as a UTC instant the poller compares.
Existing tasks were written in the machine's local time, so they take the
machine's zone. Each run of a task is a row in ``scheduler_runs``.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC
from zoneinfo import ZoneInfo

import sqlalchemy as sa
import tzlocal
from alembic import op

revision: str = "f2a9c6e1d4b7"
down_revision: str | Sequence[str] | None = "c8e4f2a6b9d1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _machine_zone() -> str:
    try:
        name = tzlocal.get_localzone_name() or "UTC"
        ZoneInfo(name)
    except Exception:  # noqa: BLE001 - a machine whose zone cannot be told reads as UTC
        return "UTC"
    return name


def upgrade() -> None:
    with op.batch_alter_table("scheduler_tasks") as batch:
        batch.add_column(sa.Column("series_id", sa.String(), server_default="", nullable=False))
        batch.add_column(
            sa.Column("permission_mode", sa.String(), server_default="default", nullable=False)
        )
        batch.add_column(sa.Column("time_zone", sa.String(), server_default="", nullable=False))
        batch.add_column(sa.Column("due_at", sa.DateTime(), nullable=True))

    zone_name = _machine_zone()
    zone = ZoneInfo(zone_name)
    tasks = sa.table(
        "scheduler_tasks",
        sa.column("id", sa.String()),
        sa.column("scheduled_at", sa.DateTime()),
        sa.column("series_id", sa.String()),
        sa.column("time_zone", sa.String()),
        sa.column("due_at", sa.DateTime()),
    )
    bind = op.get_bind()
    for task_id, scheduled_at in bind.execute(sa.select(tasks.c.id, tasks.c.scheduled_at)).all():
        due = scheduled_at.replace(tzinfo=zone, fold=0).astimezone(UTC).replace(tzinfo=None)
        bind.execute(
            tasks.update()
            .where(tasks.c.id == task_id)
            .values(series_id=task_id, time_zone=zone_name, due_at=due)
        )

    with op.batch_alter_table("scheduler_tasks") as batch:
        batch.alter_column("due_at", existing_type=sa.DateTime(), nullable=False)

    op.create_table(
        "scheduler_runs",
        sa.Column("org", sa.String(), server_default="", nullable=False),
        sa.Column("producer", sa.String(), server_default="", nullable=False),
        sa.Column("project", sa.String(), server_default="", nullable=False),
        sa.Column("run_id", sa.String(), nullable=False),
        sa.Column("task_id", sa.String(), nullable=False),
        sa.Column("occurrence_id", sa.String(), server_default="", nullable=False),
        sa.Column("session_id", sa.String(), nullable=False),
        sa.Column("title", sa.Text(), server_default="", nullable=False),
        sa.Column("fired_at", sa.DateTime(), nullable=False),
        sa.Column("ended_at", sa.DateTime(), nullable=True),
        sa.Column("outcome", sa.String(), server_default="running", nullable=False),
        sa.Column("detail", sa.Text(), server_default="", nullable=False),
        sa.Column("input_tokens", sa.Integer(), server_default="0", nullable=False),
        sa.Column("output_tokens", sa.Integer(), server_default="0", nullable=False),
        sa.Column("mode", sa.String(), server_default="default", nullable=False),
        sa.Column("effective_mode", sa.String(), server_default="", nullable=False),
        sa.Column("clamped", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("give_up_at", sa.DateTime(), nullable=True),
        sa.Column("session_deleted", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.PrimaryKeyConstraint("run_id"),
    )
    op.create_index(
        "ix_scheduler_runs_task",
        "scheduler_runs",
        ["org", "producer", "project", "task_id"],
        unique=False,
    )
    op.create_index("ix_scheduler_runs_session", "scheduler_runs", ["session_id"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_scheduler_runs_session", table_name="scheduler_runs")
    op.drop_index("ix_scheduler_runs_task", table_name="scheduler_runs")
    op.drop_table("scheduler_runs")
    with op.batch_alter_table("scheduler_tasks") as batch:
        batch.drop_column("due_at")
        batch.drop_column("time_zone")
        batch.drop_column("permission_mode")
        batch.drop_column("series_id")
