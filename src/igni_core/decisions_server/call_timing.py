"""How one call to the decisions service spent its time: loading, waiting at the gate, running."""

from __future__ import annotations

from contextvars import ContextVar
from typing import ClassVar

from pydantic import BaseModel


class CallTiming(BaseModel):
    """Filled in by the model's thread; read by the request that started it."""

    loading_s: float = 0.0
    queued_s: float = 0.0
    inference_s: float = 0.0

    _current: ClassVar[ContextVar[CallTiming | None]] = ContextVar("decisions_call", default=None)

    @classmethod
    def start(cls) -> CallTiming:
        """A new timing for this call, which the model thread it starts will see."""
        timing = cls()
        cls._current.set(timing)
        return timing

    @classmethod
    def current(cls) -> CallTiming | None:
        return cls._current.get()


__all__ = ["CallTiming"]
