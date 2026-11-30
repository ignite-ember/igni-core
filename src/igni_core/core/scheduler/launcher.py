"""Where a due task's run is started: what the scheduler asks of the backend it runs in."""

from __future__ import annotations

from abc import ABC, abstractmethod

from igni_core.core.scheduler.models import ScheduledTask
from igni_core.core.scheduler.run_handle import ScheduledRunHandle


class ScheduledRunLauncher(ABC):
    """Starts each run of a scheduled task, and takes back the runs a previous process left."""

    @abstractmethod
    async def launch(self, task: ScheduledTask) -> ScheduledRunHandle:
        """Start a run of ``task`` now; raises when it cannot start at all."""

    async def adopt_unsettled(self) -> list[ScheduledRunHandle]:
        """The runs a previous process left unfinished, picked up again."""
        return []


__all__ = ["ScheduledRunLauncher"]
