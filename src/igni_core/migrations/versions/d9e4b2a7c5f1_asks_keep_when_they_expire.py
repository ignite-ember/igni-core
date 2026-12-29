"""a waiting approval keeps when it expires

Revision ID: d9e4b2a7c5f1
Revises: c6f1d9a2b4e8
Create Date: 2026-12-29 00:00:00.000000

Each ask keeps when igni stops waiting on the person (CORE-7): when it was
raised plus the ``ttl_seconds`` of the group pack's tier rule that matched
it (``core/approvals/ask_stamp.py``). The index serves the backend's look
for the asks past it (``backend/ask_expiry.py``). Nullable: a row already
waiting, and an ask that waits until it is answered, has none.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d9e4b2a7c5f1"
down_revision: str | Sequence[str] | None = "c6f1d9a2b4e8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("waiting_approvals") as batch:
        batch.add_column(sa.Column("expires_at", sa.Integer(), nullable=True))
        batch.create_index(
            "ix_waiting_approvals_expires", ["org", "producer", "project", "expires_at"]
        )


def downgrade() -> None:
    with op.batch_alter_table("waiting_approvals") as batch:
        batch.drop_index("ix_waiting_approvals_expires")
        batch.drop_column("expires_at")
