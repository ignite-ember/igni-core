"""Which held secrets a run's shell commands get: every one, or only the names the run declared."""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Iterable, Iterator
from contextvars import ContextVar
from typing import ClassVar

from igni_core.core.run_context import CURRENT_RUN_SESSION_ID


class SecretScope:
    """The names a run declared, for the run in this context or for a session that is one run.

    A workflow run's agent and tool calls run inside :meth:`for_run`; a
    scheduled run has a session of its own, bound with :meth:`bind_session`,
    so a turn resumed after an approval is still held to it. ``None``
    everywhere means no run declared any: every held secret, as before.
    """

    _current: ClassVar[ContextVar[frozenset[str] | None]] = ContextVar(
        "igni_secret_scope", default=None
    )
    _lock: ClassVar[threading.Lock] = threading.Lock()
    _by_session: ClassVar[dict[str, frozenset[str]]] = {}

    @classmethod
    @contextlib.contextmanager
    def for_run(cls, names: Iterable[str] | None) -> Iterator[None]:
        """Hold what runs inside to ``names``; ``None`` leaves the scope as it is."""
        if names is None:
            yield
            return
        token = cls._current.set(frozenset(names))
        try:
            yield
        finally:
            with contextlib.suppress(ValueError):
                cls._current.reset(token)

    @classmethod
    def bind_session(cls, session_id: str, names: Iterable[str] | None) -> None:
        """Hold every turn of ``session_id`` to ``names``; ``None`` unbinds it."""
        with cls._lock:
            bound = dict(cls._by_session)
            if names is None:
                bound.pop(session_id, None)
            else:
                bound[session_id] = frozenset(names)
            cls._by_session = bound

    @classmethod
    def of_session(cls, session_id: str) -> frozenset[str] | None:
        """The names ``session_id`` is bound to, or ``None``."""
        return cls._by_session.get(session_id)

    @classmethod
    def current(cls) -> frozenset[str] | None:
        """The names in effect here: the run's, else the run session's, else ``None`` for all."""
        names = cls._current.get()
        if names is not None:
            return names
        session_id = CURRENT_RUN_SESSION_ID.get()
        return cls._by_session.get(session_id) if session_id else None


__all__ = ["SecretScope"]
