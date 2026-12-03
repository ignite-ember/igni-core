"""A retried model stream starts from an empty reply, so a dropped attempt never reaches history.

Agno's stream retry calls the provider again while still adding chunks to
the same ``MessageData``: the dropped attempt's signed thinking and tool
calls joined the retry's, the API refused the turn ("Invalid signature in
thinking block") and the dropped attempt's tool call ran.
"""

from __future__ import annotations

import contextlib
import copy
import dataclasses
from collections.abc import Iterator
from contextvars import ContextVar
from typing import Any, ClassVar

#: The one field a new attempt keeps: the reply's timer started before the first.
_KEPT = frozenset({"response_metrics"})


class StreamAttempt:
    """The ``MessageData`` of the reply being streamed, and how it began."""

    _current: ClassVar[ContextVar[StreamAttempt | None]] = ContextVar(
        "igni_stream_attempt", default=None
    )

    def __init__(self, stream_data: Any) -> None:
        self._data = stream_data
        self._initial = self._fields(stream_data)
        self._attempts = 0

    @classmethod
    @contextlib.contextmanager
    def watching(cls, stream_data: Any) -> Iterator[StreamAttempt | None]:
        """Watch ``stream_data`` while one reply streams into it."""
        if stream_data is None or not dataclasses.is_dataclass(stream_data):
            yield None
            return
        attempt = cls(stream_data)
        token = cls._current.set(attempt)
        try:
            yield attempt
        finally:
            # A generator closed from another context cannot reset its token.
            with contextlib.suppress(ValueError):
                cls._current.reset(token)

    @classmethod
    def begin(cls) -> None:
        """A provider call starts: after the first, the watched data starts over."""
        attempt = cls._current.get()
        if attempt is not None:
            attempt._begin()

    def _begin(self) -> None:
        self._attempts += 1
        if self._attempts == 1:
            return
        for name, value in self._initial.items():
            setattr(self._data, name, copy.deepcopy(value))

    @staticmethod
    def _fields(stream_data: Any) -> dict[str, Any]:
        return {
            f.name: copy.deepcopy(getattr(stream_data, f.name))
            for f in dataclasses.fields(stream_data)
            if f.name not in _KEPT
        }


__all__ = ["StreamAttempt"]
