"""The id of the durable workflow step a tool call is for, as its server is told it.

A step whose call was cut off may be made again. Every try carries the same
``<run>:<step>`` in the call's ``_meta``, so a server that keeps it can tell a
repeat from a new call. igni alone cannot promise that a call happens once.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import ClassVar


class StepId:
    """The step the calls made now belong to."""

    #: The key in a call's ``_meta``.
    META_KEY: ClassVar[str] = "igni/step"

    _current: ClassVar[ContextVar[str]] = ContextVar("workflow_step_id", default="")

    @classmethod
    @contextmanager
    def of(cls, workflow_run_id: str, step: str) -> Iterator[None]:
        token = cls._current.set(f"{workflow_run_id}:{step}")
        try:
            yield
        finally:
            cls._current.reset(token)

    @classmethod
    def meta(cls) -> dict[str, str]:
        """What a call made now adds to its ``_meta``."""
        current = cls._current.get()
        return {cls.META_KEY: current} if current else {}


__all__ = ["StepId"]
