"""a durable workflow run keeps its steps, and what it waits for

Revision ID: e6a1c9d3f7b4
Revises: d9e4b2a7c5f1
Create Date: 2026-12-31 00:00:00.000000

A workflow whose ``meta`` says ``durable: true`` can be continued after igni
stopped: ``workflow_runs`` keeps the run and the script it started with,
``workflow_steps`` each step's start and whole result, and ``workflow_waits``
what it waits for (``core/workflows``). The session's event log cannot serve
as the checkpoint: it cuts results short, goes on when a write fails, and
drops older runs.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e6a1c9d3f7b4"
down_revision: str | Sequence[str] | None = "d9e4b2a7c5f1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SCOPE = ("org", "producer", "project")


def _scope() -> list[sa.Column[str]]:
    return [sa.Column(name, sa.String(), server_default="", nullable=False) for name in _SCOPE]


def upgrade() -> None:
    op.create_table(
        "workflow_runs",
        sa.Column("workflow_run_id", sa.String(), nullable=False),
        sa.Column("session_id", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("script", sa.Text(), nullable=False),
        sa.Column("script_hash", sa.String(), nullable=False),
        sa.Column("format_version", sa.Integer(), nullable=False),
        sa.Column("args", sa.Text(), server_default="{}", nullable=False),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("detail", sa.Text(), server_default="", nullable=False),
        sa.Column("failed_step", sa.Text(), server_default="", nullable=False),
        sa.Column("approvals", sa.String(), nullable=True),
        sa.Column("secrets", sa.Text(), nullable=True),
        sa.Column("retry_of", sa.String(), server_default="", nullable=False),
        sa.Column("claim", sa.Integer(), server_default="1", nullable=False),
        sa.Column("owner", sa.String(), server_default="", nullable=False),
        sa.Column("heartbeat", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("started_at", sa.BigInteger(), nullable=False),
        sa.Column("ended_at", sa.BigInteger(), nullable=True),
        *_scope(),
        sa.PrimaryKeyConstraint(*_SCOPE, "workflow_run_id", name="pk_workflow_runs"),
    )
    op.create_index("ix_workflow_runs_state", "workflow_runs", [*_SCOPE, "state"])
    op.create_index("ix_workflow_runs_session", "workflow_runs", [*_SCOPE, "session_id"])
    op.create_table(
        "workflow_steps",
        sa.Column("workflow_run_id", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("fingerprint", sa.String(), nullable=False),
        sa.Column("label", sa.Text(), server_default="", nullable=False),
        sa.Column("on_interrupted", sa.String(), server_default="ask", nullable=False),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("result", sa.Text(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("attempt", sa.Integer(), server_default="1", nullable=False),
        sa.Column("finish_order", sa.Integer(), server_default="0", nullable=False),
        sa.Column("started_at", sa.BigInteger(), nullable=False),
        sa.Column("finished_at", sa.BigInteger(), nullable=True),
        *_scope(),
        sa.PrimaryKeyConstraint(*_SCOPE, "workflow_run_id", "name", name="pk_workflow_steps"),
    )
    op.create_table(
        "workflow_waits",
        sa.Column("workflow_run_id", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("request", sa.Text(), nullable=False),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("opened_at", sa.BigInteger(), nullable=False),
        sa.Column("due_at", sa.BigInteger(), nullable=True),
        sa.Column("expires_at", sa.BigInteger(), nullable=True),
        sa.Column("remind_at", sa.BigInteger(), nullable=True),
        sa.Column("resolved_at", sa.BigInteger(), nullable=True),
        sa.Column("answer", sa.Text(), nullable=True),
        sa.Column("answered_by", sa.String(), server_default="", nullable=False),
        sa.Column("via", sa.String(), server_default="", nullable=False),
        *_scope(),
        sa.PrimaryKeyConstraint(*_SCOPE, "workflow_run_id", "name", name="pk_workflow_waits"),
    )
    op.create_index("ix_workflow_waits_due", "workflow_waits", [*_SCOPE, "state", "due_at"])


def downgrade() -> None:
    op.drop_index("ix_workflow_waits_due", table_name="workflow_waits")
    op.drop_table("workflow_waits")
    op.drop_table("workflow_steps")
    op.drop_index("ix_workflow_runs_session", table_name="workflow_runs")
    op.drop_index("ix_workflow_runs_state", table_name="workflow_runs")
    op.drop_table("workflow_runs")
