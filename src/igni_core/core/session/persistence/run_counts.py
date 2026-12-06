"""How many runs each session has stored, counted where they are stored.

The session list shows each chat's run count. Agno only gives it by
reading every run of every chat; this counts the rows instead, the rows
Agno would read back: a run that names neither an agent nor a team is
one Agno drops when it reads a session.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import column, func, or_, select, table
from sqlalchemy.exc import OperationalError, ProgrammingError

from igni_core.core.session.schemas import SessionRunCount


class RunCounts:
    """Counts a database's stored runs per session."""

    CHUNK = 500
    """Session ids per query, under SQLite's oldest bound-parameter limit."""

    @classmethod
    async def of(cls, db: Any, session_ids: list[str]) -> list[SessionRunCount]:
        """Each session's run count; a scoped database counts its own scope's."""
        scoped = getattr(db, "count_session_runs", None)
        if callable(scoped):
            counted: list[SessionRunCount] = await scoped(session_ids)
            return counted
        return await cls.query(db, session_ids)

    @classmethod
    async def query(
        cls, db: Any, session_ids: list[str], *, user_id: str | None = None
    ) -> list[SessionRunCount]:
        """Count the runs stored under ``session_ids``, only ``user_id``'s when given."""
        runs = table(
            db.runs_table_name,
            column("session_id"),
            column("agent_id"),
            column("team_id"),
            column("user_id"),
            schema=getattr(db, "db_schema", None) or None,
        )
        found: dict[str, int] = {}
        unique = list(dict.fromkeys(session_ids))
        for start in range(0, len(unique), cls.CHUNK):
            chunk = unique[start : start + cls.CHUNK]
            stmt = (
                select(runs.c.session_id, func.count())
                .where(
                    runs.c.session_id.in_(chunk),
                    or_(runs.c.agent_id.is_not(None), runs.c.team_id.is_not(None)),
                )
                .group_by(runs.c.session_id)
            )
            if user_id is not None:
                stmt = stmt.where(runs.c.user_id == user_id)
            try:
                async with db.async_session_factory() as sess:
                    rows = (await sess.execute(stmt)).all()
            except (OperationalError, ProgrammingError):
                # No runs table yet: nothing has been stored.
                return [SessionRunCount(session_id=s) for s in unique]
            found.update({str(row[0]): int(row[1]) for row in rows})
        return [SessionRunCount(session_id=s, runs=found.get(s, 0)) for s in unique]


__all__ = ["RunCounts"]
