"""What Agno does to its content columns inside the database, done here instead.

``docs/CLOUD.md`` §9, "Sealed rows". A few of Agno's queries work on a
content column in SQL: they rename a session with ``jsonb_set``, cancel
a run the same way, and search memories, topics and learnings with
``ILIKE`` on the column's text. Over sealed columns those would fail
(``jsonb_set`` on a sealed string) or find nothing, so while
:class:`~igni_cloud.storage.sealed_columns.SealedRows` is installed
:class:`~igni_cloud.storage.scoped_agno.ScopedAsyncPostgresDb` calls
these instead: they read the rows through the sealed columns (so they
arrive opened), change or match them here, and write them back sealed,
in one transaction with the rows locked where Agno's single statement
was atomic. Everything else of Agno's reads and writes whole values and
needs nothing.
"""

from __future__ import annotations

import json
import re
import time
from typing import TYPE_CHECKING, Any

from agno.db.base import SessionType
from agno.db.schemas.memory import UserMemory
from agno.db.utils import (
    deserialize_session,
    learning_search_patterns,
    merge_runs_table_with_legacy_blob,
)
from agno.utils.string import sanitize_postgres_string
from sqlalchemy import select, update

if TYPE_CHECKING:
    from agno.db.postgres import AsyncPostgresDb


class LikePattern:
    """A SQL ``LIKE`` pattern (escape ``\\``), matched in Python."""

    def __init__(self, pattern: str, *, ignore_case: bool) -> None:
        regex: list[str] = []
        escaped = False
        for char in pattern:
            if escaped:
                regex.append(re.escape(char))
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == "%":
                regex.append(".*")
            elif char == "_":
                regex.append(".")
            else:
                regex.append(re.escape(char))
        flags = re.DOTALL | (re.IGNORECASE if ignore_case else 0)
        self._regex = re.compile("".join(regex), flags)

    def matches(self, text: str) -> bool:
        return self._regex.fullmatch(text) is not None


class SealedAgno:
    """Agno's in-database work on content columns, for sealed ones."""

    @staticmethod
    def as_text(value: Any) -> str:
        """A JSON value as PostgreSQL's ``::text`` renders it, near enough to match on."""
        return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)

    # ── Sessions ──────────────────────────────────────────────────

    @classmethod
    async def rename_session(
        cls,
        db: AsyncPostgresDb,
        *,
        session_id: str,
        session_type: SessionType | None,
        session_name: str,
        user_id: str,
        deserialize: bool | None,
    ) -> Any:
        """``AsyncPostgresDb.rename_session``, with the name set here."""
        table = await db._get_table(table_type="sessions")
        if table is None:
            return None
        runs_table = await db._get_table(table_type="runs")
        async with db.async_session_factory() as sess, sess.begin():
            where = [table.c.session_id == session_id, table.c.user_id == user_id]
            if session_type is not None:
                where.append(table.c.session_type == session_type.value)
            row = (
                await sess.execute(select(table.c.session_data).where(*where).with_for_update())
            ).first()
            if row is None:
                return None
            data = dict(row.session_data or {})
            data["session_name"] = sanitize_postgres_string(session_name)
            renamed = (
                await sess.execute(
                    update(table).where(*where).values(session_data=data).returning(*table.c)
                )
            ).first()
            if renamed is None:
                return None
            session = dict(renamed._mapping)
            if runs_table is not None:
                runs = await db._get_session_runs_data(
                    sess=sess, runs_table=runs_table, session_id=session_id
                )
                session["runs"] = merge_runs_table_with_legacy_blob(runs, session.get("runs"))
        if not deserialize:
            return session
        return deserialize_session(session_type, session)

    # ── Runs ──────────────────────────────────────────────────────

    @classmethod
    async def cancel_pending_run(
        cls,
        db: AsyncPostgresDb,
        *,
        run_id: str,
        session_id: str,
        reason: str,
        user_id: str | None,
        expected_status: str,
    ) -> bool:
        """``cancel_pending_run_statement``'s patch, with the run locked meanwhile."""
        if expected_status not in {"PENDING", "RUNNING"}:
            raise ValueError("Only Pending or Running runs can be cancelled by recovery")
        table = await db._get_table(table_type="runs")
        if table is None:
            return False
        where = [
            table.c.run_id == run_id,
            table.c.session_id == session_id,
            table.c.status == expected_status,
            (table.c.user_id == user_id) | table.c.user_id.is_(None),
        ]
        async with db.async_session_factory() as sess, sess.begin():
            row = (
                await sess.execute(select(table.c.run_data).where(*where).with_for_update())
            ).first()
            if row is None:
                return False
            data = dict(row.run_data or {})
            data["status"] = "CANCELLED"
            if not data.get("content"):
                data["content"] = reason
            done = await sess.execute(
                update(table)
                .where(*where)
                .values(status="CANCELLED", run_data=data, updated_at=int(time.time()))
                .returning(table.c.run_id)
            )
            return done.scalar_one_or_none() is not None

    # ── Memories ──────────────────────────────────────────────────

    @classmethod
    async def memory_topics(cls, db: AsyncPostgresDb, *, user_id: str) -> list[str]:
        """``get_all_memory_topics``: every topic of the user's memories, once each."""
        table = await db._get_table(table_type="memories")
        if table is None:
            return []
        async with db.async_session_factory() as sess:
            rows = (
                await sess.execute(select(table.c.topics).where(table.c.user_id == user_id))
            ).all()
        topics: dict[str, None] = {}
        for (value,) in rows:
            if isinstance(value, list):
                for topic in value:
                    if isinstance(topic, str):
                        topics.setdefault(topic)
        return list(topics)

    @classmethod
    def memory_matches(
        cls, row: dict[str, Any], *, topics: list[str] | None, search_content: str | None
    ) -> bool:
        """Agno's memory filters: each topic quoted in the topics' text, the text in the memory's."""
        if topics is not None:
            text = cls.as_text(row.get("topics"))
            if not all(f'"{topic}"' in text for topic in topics):
                return False
        if search_content is not None:
            pattern = LikePattern(f"%{search_content}%", ignore_case=True)
            if not pattern.matches(cls.as_text(row.get("memory"))):
                return False
        return True

    @classmethod
    def page_of_memories(
        cls,
        found: tuple[list[dict[str, Any]], int],
        *,
        topics: list[str] | None,
        search_content: str | None,
        limit: int | None,
        page: int | None,
        deserialize: bool | None,
    ) -> list[UserMemory] | tuple[list[dict[str, Any]], int]:
        """The memories that match, counted, then paged as Agno pages them."""
        rows, _ = found
        matching = [
            row
            for row in rows
            if cls.memory_matches(row, topics=topics, search_content=search_content)
        ]
        total = len(matching)
        if limit is not None:
            start = (page - 1) * limit if page is not None else 0
            matching = matching[start : start + limit]
        if not deserialize:
            return matching, total
        return [UserMemory.from_dict(row) for row in matching]

    # ── Learnings ─────────────────────────────────────────────────

    @classmethod
    async def search_learnings(
        cls,
        db: AsyncPostgresDb,
        *,
        query: str,
        filters: dict[str, str | None],
        limit: int | None,
    ) -> list[dict[str, Any]]:
        """``search_learnings``: the filters in SQL, the text match here."""
        table = await db._get_table(table_type="learnings")
        if table is None:
            return []
        patterns = [
            LikePattern(pattern, ignore_case=True) for pattern in learning_search_patterns(query)
        ]
        if not patterns:
            return []
        stmt = select(table)
        for name, value in filters.items():
            if value is not None:
                stmt = stmt.where(table.c[name] == value)
        stmt = stmt.order_by(table.c.updated_at.desc().nulls_last())
        async with db.async_session_factory() as sess:
            rows = [dict(row._mapping) for row in (await sess.execute(stmt)).fetchall()]
        found = [
            row
            for row in rows
            if any(pattern.matches(cls.as_text(row.get("content"))) for pattern in patterns)
        ]
        return found[:limit] if limit is not None else found


__all__ = ["LikePattern", "SealedAgno"]
