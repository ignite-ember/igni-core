"""A chat's size as ``count_context_tokens`` gives it, kept as its runs are written.

The size is the last measured answer's count plus the messages after it,
so the newest run that holds a measured answer decides it alone. Each
run write of this process keeps that run's figure; any write it cannot
place drops the figure, and the next count reads the chat once.
"""

from __future__ import annotations

from typing import Any, ClassVar
from weakref import WeakKeyDictionary

from agno.run.base import HISTORY_SKIP_STATUSES, RunStatus

from igni_core.core.session.schemas import ContextSize
from igni_core.core.session.token_estimate import TokenEstimate


class ContextSizes:
    """The size of each chat a database's runs were written for, per database."""

    _held: ClassVar[WeakKeyDictionary[Any, dict[str, ContextSize]]] = WeakKeyDictionary()

    # ── Reading ─────────────────────────────────────────────────

    @classmethod
    def get(cls, db: Any, session_id: str) -> int | None:
        """The size kept for ``session_id``, or ``None`` when none is kept."""
        held = cls._of(db).get(cls.key(db, session_id))
        return held.tokens if held is not None else None

    @classmethod
    def keep_read(cls, db: Any, session_id: str, tokens: int) -> None:
        """Keep a size read off the whole chat, until any of its runs is written."""
        cls._of(db)[cls.key(db, session_id)] = ContextSize(tokens=tokens)

    @staticmethod
    def key(db: Any, session_id: str) -> str:
        """The id ``db`` stores ``session_id`` under: a scoped database's own key."""
        stored_id = getattr(db, "stored_id", None)
        return str(stored_id(session_id)) if callable(stored_id) else session_id

    # ── What the database is told ───────────────────────────────

    @classmethod
    def saw_run(cls, db: Any, stored_session_id: str, run: Any, run_index: int | None) -> None:
        """A run of ``stored_session_id`` was written: keep its figure, keep the old one, or forget."""
        if isinstance(run, dict):
            if not run.get("parent_run_id"):
                cls._of(db).pop(stored_session_id, None)
            return
        if getattr(run, "parent_run_id", None):
            # The history is the chat's own turns; a member's run is not one.
            return
        held_by = cls._of(db)
        held = held_by.get(stored_session_id)
        run_id = str(getattr(run, "run_id", "") or "")
        skipped = cls._skipped(getattr(run, "status", None))
        if held is not None and held.run_id:
            place = cls._place(held, run_id, getattr(run, "created_at", None), run_index)
            if place == "older":
                return
            if place == "unknown":
                held_by.pop(stored_session_id, None)
                return
            if skipped and run_id != held.run_id:
                # A newer run the history leaves out adds nothing after the answer.
                return
        if skipped:
            held_by.pop(stored_session_id, None)
            return
        tokens = cls.figure(getattr(run, "messages", None) or [])
        if tokens is None:
            held_by.pop(stored_session_id, None)
            return
        held_by[stored_session_id] = ContextSize(
            tokens=tokens,
            run_id=run_id,
            created_at=getattr(run, "created_at", None),
            run_index=run_index,
        )

    @classmethod
    def forget_runs(cls, db: Any, run_ids: list[str]) -> None:
        """Runs were deleted: a size read off the chat, or from one of them, no longer holds."""
        gone = set(run_ids)
        held_by = cls._of(db)
        for key, held in list(held_by.items()):
            if not held.run_id or held.run_id in gone:
                held_by.pop(key, None)

    @classmethod
    def forget_sessions(cls, db: Any, stored_session_ids: list[str]) -> None:
        """Chats were deleted."""
        held_by = cls._of(db)
        for key in stored_session_ids:
            held_by.pop(key, None)

    # ── The figure ──────────────────────────────────────────────

    @staticmethod
    def figure(messages: list[Any]) -> int | None:
        """The chat's size when ``messages`` are its newest turn, or ``None`` when they cannot say.

        ``None`` when no answer in them was measured, or when a system
        message follows that answer: the whole chat decides then.
        """
        shown = [m for m in messages if not getattr(m, "from_history", False)]
        at = TokenEstimate.last_answer_at(shown)
        if at is None:
            return None
        tail = shown[at:]
        if any(getattr(m, "role", None) == "system" for m in tail[1:]):
            return None
        return TokenEstimate.of(tail)

    # ── Internals ───────────────────────────────────────────────

    @classmethod
    def _of(cls, db: Any) -> dict[str, ContextSize]:
        held = cls._held.get(db)
        if held is None:
            held = {}
            cls._held[db] = held
        return held

    @staticmethod
    def _place(held: ContextSize, run_id: str, created_at: Any, run_index: int | None) -> str:
        """``older`` (before the run the size came from), ``newer`` (it, or after it) or ``unknown``."""
        if run_id == held.run_id:
            return "newer"
        if run_index is not None and held.run_index is not None:
            return "older" if run_index < held.run_index else "newer"
        if isinstance(created_at, int) and held.created_at is not None:
            if created_at < held.created_at:
                return "older"
            if created_at > held.created_at:
                return "newer"
        return "unknown"

    @staticmethod
    def _skipped(status: Any) -> bool:
        """Whether the history leaves a run of ``status`` out."""
        try:
            return RunStatus(status) in HISTORY_SKIP_STATUSES
        except ValueError:
            return False


__all__ = ["ContextSizes"]
