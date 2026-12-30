"""a waiting approval keeps from which tier its pack wanted a decision signed

Revision ID: a3d7e5b9c1f4
Revises: f2c4a8d1e6b3
Create Date: 2026-12-27 00:00:00.000000

Each ask keeps the group pack's ``approvals.require_signed_from_tier`` as it
was raised (``core/approvals/ask_stamp.py``), so an ask published to
DocChain after a restart tells it the tier it was raised under. Nullable: a
row already waiting, and one whose pack needed no signature, has none.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a3d7e5b9c1f4"
down_revision: str | Sequence[str] | None = "f2c4a8d1e6b3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("waiting_approvals") as batch:
        batch.add_column(sa.Column("signed_from_tier", sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("waiting_approvals") as batch:
        batch.drop_column("signed_from_tier")
