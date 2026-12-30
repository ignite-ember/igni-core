"""``docchain_asks``: the asks published to DocChain, and what came of them.

One row per ask, kept after the ask is answered: it is the outbox the
publisher retries from while DocChain is down, the way back from a DocChain
document to the session and requirement that asked, and the record of the
call's outcome until its result is published.
"""

from __future__ import annotations

from sqlalchemy import Index, Integer, PrimaryKeyConstraint, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from igni_core.core.db.base import Base
from igni_core.core.db.scope import ScopedColumns


class DocChainAskModel(ScopedColumns, Base):
    __tablename__ = "docchain_asks"
    __table_args__ = (
        PrimaryKeyConstraint(
            "org", "producer", "project", "requirement_id", name="pk_docchain_asks"
        ),
        Index("ix_docchain_asks_slug", "org", "producer", "project", "slug"),
        Index("ix_docchain_asks_session", "org", "producer", "project", "session_id"),
    )

    requirement_id: Mapped[str] = mapped_column(String, nullable=False)
    session_id: Mapped[str] = mapped_column(String, nullable=False)
    run_id: Mapped[str] = mapped_column(String, nullable=False, server_default="")
    #: The :class:`~.documents.AskDocument` to publish, as JSON.
    document: Mapped[str] = mapped_column(Text, nullable=False)
    action_digest: Mapped[str] = mapped_column(String, nullable=False)
    nonce: Mapped[str] = mapped_column(String, nullable=False)
    #: Epoch seconds after which the ask is not acted on.
    expires_at: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[int] = mapped_column(Integer, nullable=False)
    #: Where DocChain keeps it, once published: its slug and version.
    slug: Mapped[str | None] = mapped_column(String, nullable=True)
    version_n: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: Publishing attempts that failed, and when the next may be made.
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    next_attempt_at: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    #: How the ask was settled: ``approve`` or ``decline`` from DocChain, or
    #: ``expired`` when igni stopped waiting first (CORE-7). Set once: the
    #: first that settles it wins.
    settled: Mapped[str | None] = mapped_column(String, nullable=True)
    #: Why the last approval read from DocChain was not acted on: its phone signature
    #: did not hold (CORE-11). The ask kept waiting.
    refused: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: What came of the approved call: ``succeeded`` or ``failed``, and when it ran.
    outcome: Mapped[str | None] = mapped_column(String, nullable=True)
    started_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ended_at: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: ``published`` once its result is in DocChain, or why DocChain refused it.
    result_state: Mapped[str | None] = mapped_column(String, nullable=True)
