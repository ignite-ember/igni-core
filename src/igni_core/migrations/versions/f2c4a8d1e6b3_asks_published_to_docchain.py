"""asks published to DocChain are kept until DocChain has them and their result

Revision ID: f2c4a8d1e6b3
Revises: e8b3f1c6a2d9
Create Date: 2026-12-27 00:00:00.000000

``docchain_asks``: one row per ask of tier 1 or higher, kept from when it is
raised until DocChain has it, its decision and the result of its call
(``core/approvals/docchain/``). The publisher retries from it while DocChain
is down; a decision finds its session and requirement through it.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f2c4a8d1e6b3"
down_revision: str | Sequence[str] | None = "e8b3f1c6a2d9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "docchain_asks",
        sa.Column("org", sa.String(), nullable=False, server_default=""),
        sa.Column("producer", sa.String(), nullable=False, server_default=""),
        sa.Column("project", sa.String(), nullable=False, server_default=""),
        sa.Column("requirement_id", sa.String(), nullable=False),
        sa.Column("session_id", sa.String(), nullable=False),
        sa.Column("run_id", sa.String(), nullable=False, server_default=""),
        sa.Column("document", sa.Text(), nullable=False),
        sa.Column("action_digest", sa.String(), nullable=False),
        sa.Column("nonce", sa.String(), nullable=False),
        sa.Column("expires_at", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.Integer(), nullable=False),
        sa.Column("slug", sa.String(), nullable=True),
        sa.Column("version_n", sa.Integer(), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_attempt_at", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("settled", sa.String(), nullable=True),
        sa.Column("outcome", sa.String(), nullable=True),
        sa.Column("started_at", sa.Integer(), nullable=True),
        sa.Column("ended_at", sa.Integer(), nullable=True),
        sa.Column("result_state", sa.String(), nullable=True),
        sa.PrimaryKeyConstraint(
            "org", "producer", "project", "requirement_id", name="pk_docchain_asks"
        ),
    )
    op.create_index(
        "ix_docchain_asks_slug", "docchain_asks", ["org", "producer", "project", "slug"]
    )
    op.create_index(
        "ix_docchain_asks_session", "docchain_asks", ["org", "producer", "project", "session_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_docchain_asks_session", table_name="docchain_asks")
    op.drop_index("ix_docchain_asks_slug", table_name="docchain_asks")
    op.drop_table("docchain_asks")
