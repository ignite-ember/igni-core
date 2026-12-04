"""The turn's wall clock, stopped while the turn waits on a person.

A turn runs under ``asyncio.timeout(budget.run_timeout)``. An approval
has no expiry, so the time a person takes to answer is not the turn's:
while any approval of the turn waits, the timeout is stopped and the
budget's elapsed time stands still. Several waits may overlap (a
team's members); the clock restarts when the last one ends.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Iterator
from contextvars import ContextVar
from typing import ClassVar

from igni_core.core.limits.turn_budget import TurnBudget


class TurnClock:
    """One turn's timeout and budget, paused while a person is being asked."""

    _active: ClassVar[ContextVar[TurnClock | None]] = ContextVar("igni_turn_clock", default=None)

    def __init__(self, timeout: asyncio.Timeout, budget: TurnBudget) -> None:
        self._timeout = timeout
        self._budget = budget
        self._waits = 0
        self._remaining: float | None = None

    @classmethod
    @contextlib.asynccontextmanager
    async def running(cls, budget: TurnBudget) -> AsyncIterator[TurnClock]:
        """Run the turn under its wall clock, as ``asyncio.timeout`` does."""
        async with asyncio.timeout(budget.run_timeout) as timeout:
            clock = cls(timeout, budget)
            token = cls._active.set(clock)
            try:
                yield clock
            finally:
                with contextlib.suppress(ValueError):
                    cls._active.reset(token)

    @classmethod
    def current(cls) -> TurnClock | None:
        """The clock of the turn in flight, or ``None`` outside one."""
        return cls._active.get()

    @property
    def expired(self) -> bool:
        """Whether the turn's wall clock ran out."""
        return self._timeout.expired()

    @classmethod
    @contextlib.contextmanager
    def waiting_on_person(cls) -> Iterator[None]:
        """The turn waits on a person inside: its clock stands still."""
        clock = cls._active.get()
        if clock is None:
            yield
            return
        clock._begin()
        try:
            yield
        finally:
            clock._end()

    def _begin(self) -> None:
        self._waits += 1
        if self._waits > 1:
            return
        self._budget.begin_wait()
        when = self._timeout.when()
        if when is None or self._timeout.expired():
            return
        self._remaining = when - asyncio.get_running_loop().time()
        with contextlib.suppress(RuntimeError):
            self._timeout.reschedule(None)

    def _end(self) -> None:
        self._waits -= 1
        if self._waits > 0:
            return
        self._budget.end_wait()
        if self._remaining is None:
            return
        loop = asyncio.get_running_loop()
        # A turn already over has no clock left to restart.
        with contextlib.suppress(RuntimeError):
            self._timeout.reschedule(loop.time() + max(self._remaining, 0.0))
        self._remaining = None


__all__ = ["TurnClock"]
