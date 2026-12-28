"""an ask published to DocChain keeps why an approval of it was not acted on

Revision ID: c6f1d9a2b4e8
Revises: a3d7e5b9c1f4
Create Date: 2026-12-28 00:00:00.000000

From an ask's signing tier, igni checks the phone signature DocChain keeps
with an approval before the call runs (CORE-11,
``core/approvals/docchain/device_signatures.py``). An approval whose
signature does not hold leaves the ask waiting, and the reason is kept on
the ask's row. Nullable: no approval of most asks is ever refused.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c6f1d9a2b4e8"
down_revision: str | Sequence[str] | None = "a3d7e5b9c1f4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("docchain_asks") as batch:
        batch.add_column(sa.Column("refused", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("docchain_asks") as batch:
        batch.drop_column("refused")
