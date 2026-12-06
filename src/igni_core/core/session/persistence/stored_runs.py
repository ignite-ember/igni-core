"""Runs written without the system prompt Agno copies into each one.

Agno stores the whole system prompt in every run (~50 KB of a ~57 KB
run) and reads every run of a chat back on each turn. A finished run is
written with a placeholder in its place (:class:`SystemPromptPlaceholder`):
the history the model is shown leaves the system role out, so what it
receives is unchanged. A run that can still be continued — paused, or
still going — keeps its prompt, because Agno continues a run from the
prompt stored with it. Runs stored before keep theirs until rewritten.
"""

from __future__ import annotations

import copy
import functools
from typing import Any, ClassVar

from agno.db.sqlite.async_sqlite import AsyncSqliteDb
from agno.run.base import RunStatus

from igni_core.core.session.persistence.context_sizes import ContextSizes
from igni_core.core.session.system_prompt_placeholder import SystemPromptPlaceholder

_DB_CLASSES: list[type] = [AsyncSqliteDb]
try:
    from agno.db.postgres.async_postgres import AsyncPostgresDb
except ImportError:  # pragma: no cover - the cloud extra is not always installed
    pass
else:
    _DB_CLASSES.append(AsyncPostgresDb)


class StoredRuns:
    """What a run is stored as, and the database writes that store it."""

    FINISHED: ClassVar[frozenset[RunStatus]] = frozenset({RunStatus.completed, RunStatus.cancelled})
    """The statuses a run is never continued from: Agno refuses a cancelled
    run, and igni continues only paused ones."""

    _installed: ClassVar[bool] = False

    @classmethod
    def install(cls) -> None:
        """Patch the run writes and deletes of Agno's databases, once per process."""
        if cls._installed:
            return
        for db_class in _DB_CLASSES:
            _patch_db_class(db_class)
        cls._installed = True

    @classmethod
    def for_storage(cls, run: Any) -> Any:
        """``run`` as it is stored: a finished run's system prompts as placeholders.

        A copy when anything changes; the run the caller holds keeps its
        messages. A dict, or a run that can still be continued, is
        returned as it is.
        """
        if isinstance(run, dict) or not cls._finished(getattr(run, "status", None)):
            return run
        messages = getattr(run, "messages", None) or []
        slim = [SystemPromptPlaceholder.of(m) for m in messages]
        members = getattr(run, "member_responses", None) or []
        slim_members = [cls.for_storage(m) for m in members]
        changed_messages = any(a is not b for a, b in zip(slim, messages, strict=True))
        changed_members = any(a is not b for a, b in zip(slim_members, members, strict=True))
        if not (changed_messages or changed_members):
            return run
        stored = copy.copy(run)
        if changed_messages:
            stored.messages = slim
        if changed_members:
            stored.member_responses = slim_members
        return stored

    @classmethod
    def _finished(cls, status: Any) -> bool:
        try:
            return RunStatus(status) in cls.FINISHED
        except ValueError:
            return False


def _patch_db_class(db_class: Any) -> None:
    """One database's run writes store the slim run and keep the chat's size."""
    upsert_run = db_class.upsert_run
    delete_run = db_class.delete_run
    delete_runs = db_class.delete_runs
    delete_session = db_class.delete_session
    delete_sessions = db_class.delete_sessions

    @functools.wraps(upsert_run)
    async def stored_upsert_run(
        self: Any,
        run: Any,
        session_id: str,
        user_id: str | None = None,
        run_index: int | None = None,
    ) -> None:
        """The run, stored slim; the chat's size kept from it."""
        await upsert_run(
            self,
            StoredRuns.for_storage(run),
            session_id=session_id,
            user_id=user_id,
            run_index=run_index,
        )
        ContextSizes.saw_run(self, session_id, run, run_index)

    @functools.wraps(delete_run)
    async def stored_delete_run(self: Any, run_id: str) -> bool:
        ContextSizes.forget_runs(self, [run_id])
        return bool(await delete_run(self, run_id))

    @functools.wraps(delete_runs)
    async def stored_delete_runs(self: Any, run_ids: list[str]) -> None:
        ContextSizes.forget_runs(self, list(run_ids))
        await delete_runs(self, run_ids)

    @functools.wraps(delete_session)
    async def stored_delete_session(self: Any, session_id: str, user_id: str | None = None) -> bool:
        ContextSizes.forget_sessions(self, [session_id])
        return bool(await delete_session(self, session_id, user_id=user_id))

    @functools.wraps(delete_sessions)
    async def stored_delete_sessions(
        self: Any, session_ids: list[str], user_id: str | None = None
    ) -> None:
        ContextSizes.forget_sessions(self, list(session_ids))
        await delete_sessions(self, session_ids, user_id=user_id)

    db_class.upsert_run = stored_upsert_run
    db_class.delete_run = stored_delete_run
    db_class.delete_runs = stored_delete_runs
    db_class.delete_session = stored_delete_session
    db_class.delete_sessions = stored_delete_sessions


__all__ = ["StoredRuns"]
