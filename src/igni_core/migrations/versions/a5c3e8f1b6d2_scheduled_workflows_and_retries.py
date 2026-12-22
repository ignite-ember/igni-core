"""a scheduled task may start a workflow and try a failed run again

Revision ID: a5c3e8f1b6d2
Revises: f2a9c6e1d4b7
Create Date: 2026-12-22 00:00:00.000000

A task names the workflow it starts (and its input) instead of a prompt,
how many times a failed run is tried again, and, for a retry, which try it
is and which run it follows. A run records the same, and its workflow run.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a5c3e8f1b6d2"
down_revision: str | Sequence[str] | None = "f2a9c6e1d4b7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("scheduler_tasks") as batch:
        batch.add_column(sa.Column("workflow", sa.String(), server_default="", nullable=False))
        batch.add_column(sa.Column("workflow_args", sa.Text(), server_default="{}", nullable=False))
        batch.add_column(sa.Column("retries", sa.Integer(), server_default="0", nullable=False))
        batch.add_column(sa.Column("attempt", sa.Integer(), server_default="0", nullable=False))
        batch.add_column(sa.Column("retry_of", sa.String(), server_default="", nullable=False))
    with op.batch_alter_table("scheduler_runs") as batch:
        batch.add_column(sa.Column("attempt", sa.Integer(), server_default="0", nullable=False))
        batch.add_column(sa.Column("retry_of", sa.String(), server_default="", nullable=False))
        batch.add_column(
            sa.Column("workflow_run_id", sa.String(), server_default="", nullable=False)
        )


def downgrade() -> None:
    with op.batch_alter_table("scheduler_runs") as batch:
        batch.drop_column("workflow_run_id")
        batch.drop_column("retry_of")
        batch.drop_column("attempt")
    with op.batch_alter_table("scheduler_tasks") as batch:
        batch.drop_column("retry_of")
        batch.drop_column("attempt")
        batch.drop_column("retries")
        batch.drop_column("workflow_args")
        batch.drop_column("workflow")
