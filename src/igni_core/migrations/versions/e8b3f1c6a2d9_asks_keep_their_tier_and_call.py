"""a waiting approval keeps the tier, the pack and the call it was raised with

Revision ID: e8b3f1c6a2d9
Revises: b7d1f4a9c2e8
Create Date: 2026-12-25 00:00:00.000000

Each ask carries a risk tier from the group pack's ``approvals.tiers``, the
pack's ETag, the digest of the exact call it approves and a nonce
(``core/approvals/ask_stamp.py``). Its row keeps them, so an ask shown again
after a restart carries what it was raised with. Nullable: a row already
waiting, and one nobody is shown, has none.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e8b3f1c6a2d9"
down_revision: str | Sequence[str] | None = "b7d1f4a9c2e8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("waiting_approvals") as batch:
        batch.add_column(sa.Column("tier", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("policy_etag", sa.String(), nullable=True))
        batch.add_column(sa.Column("action_digest", sa.String(), nullable=True))
        batch.add_column(sa.Column("nonce", sa.String(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("waiting_approvals") as batch:
        batch.drop_column("nonce")
        batch.drop_column("action_digest")
        batch.drop_column("policy_etag")
        batch.drop_column("tier")
