"""One run of a scheduled task, as the scheduler waits on it."""

from __future__ import annotations

from abc import ABC, abstractmethod

from igni_core.core.scheduler.run_record import ScheduledRun


class ScheduledRunHandle(ABC):
    """A run its launcher started: where it stands, and the two moments the scheduler waits for."""

    @property
    @abstractmethod
    def run(self) -> ScheduledRun:
        """The run's record as it stands now."""

    @abstractmethod
    async def first_stop(self) -> ScheduledRun:
        """Wait until the run ends or pauses on the person; the record then."""

    @abstractmethod
    async def settled(self) -> ScheduledRun:
        """Wait until the run is over — answered, or given up; the record then."""

    @abstractmethod
    async def abort(self, reason: str) -> ScheduledRun:
        """Stop the run now and record it failed for ``reason``."""

    async def set_aside(self) -> bool:
        """Leave the run as it is while igni stops, to be adopted by the next start.

        ``True`` when the run's work goes on then: it is still ``running`` and
        :meth:`first_stop` returns. ``False``, as for a turn, when it must be stopped.
        """
        return False


__all__ = ["ScheduledRunHandle"]
