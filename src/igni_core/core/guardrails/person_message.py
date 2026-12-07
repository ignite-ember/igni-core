"""The text the person sent, for a guardrail to place what it finds."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar


class PersonMessage:
    """The message the current turn carries from the person, before igni wraps it.

    The guardrails read the message the model would get: the person's text
    inside a ``<system-context>`` header, attached files and hook context.
    A position counted in that is no use to the person, so the run binds
    their own text here and the PII guardrail counts within it.
    """

    _current: ContextVar[str | None] = ContextVar("igni_person_message", default=None)

    @classmethod
    @contextmanager
    def bound(cls, text: str) -> Iterator[None]:
        """Bind ``text`` as the person's message for the block."""
        token = cls._current.set(text)
        try:
            yield
        finally:
            cls._current.reset(token)

    @classmethod
    def current(cls) -> str | None:
        """The bound message, or ``None`` outside a turn."""
        return cls._current.get()
