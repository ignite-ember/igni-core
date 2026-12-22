"""a scheduled task may hold its runs to named secrets

Revision ID: b7d1f4a9c2e8
Revises: a5c3e8f1b6d2
Create Date: 2026-12-22 00:00:00.000000

A task lists the only secrets its runs' shell commands get (null for all of
them), and each run records the names it was given, never a value.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b7d1f4a9c2e8"
down_revision: str | Sequence[str] | None = "a5c3e8f1b6d2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("scheduler_tasks") as batch:
        batch.add_column(sa.Column("secrets", sa.Text(), nullable=True))
    with op.batch_alter_table("scheduler_runs") as batch:
        batch.add_column(sa.Column("secrets", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("scheduler_runs") as batch:
        batch.drop_column("secrets")
    with op.batch_alter_table("scheduler_tasks") as batch:
        batch.drop_column("secrets")
