"""Whether the spawn a tool call ran failed, for that call's audit entry."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from contextvars import ContextVar
from typing import ClassVar


class SpawnOutcome:
    """The failure of the spawn run by the tool call being audited, if any."""

    _current: ClassVar[ContextVar[SpawnOutcome | None]] = ContextVar(
        "igni_spawn_outcome", default=None
    )

    def __init__(self) -> None:
        #: The failure's type name; ``None`` while the spawn has not failed.
        self.error_type: str | None = None

    @classmethod
    @contextlib.contextmanager
    def watching(cls) -> Iterator[SpawnOutcome]:
        """Watch the tool call run inside: a spawn it runs reports here."""
        outcome = cls()
        token = cls._current.set(outcome)
        try:
            yield outcome
        finally:
            cls._current.reset(token)

    @classmethod
    @contextlib.contextmanager
    def claimed(cls) -> Iterator[SpawnOutcome | None]:
        """The watching call's outcome, hidden from the spawns nested below."""
        outcome = cls._current.get()
        token = cls._current.set(None)
        try:
            yield outcome
        finally:
            cls._current.reset(token)

    def fail(self, error_type: str) -> None:
        """The spawn failed with ``error_type``."""
        self.error_type = error_type


__all__ = ["SpawnOutcome"]
