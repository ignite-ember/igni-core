"""What the scheduler tells its listeners when a run starts and when it is over."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel

from igni_core.core.scheduler.run_outcome import RunOutcome
from igni_core.core.scheduler.run_record import ScheduledRun


class ScheduledRunEvent(BaseModel):
    """One run of a task, started or over: the task, the run's session, how it stands."""

    task_id: str
    description: str
    session_id: str = ""
    run_id: str = ""
    fired_at: datetime | None = None
    outcome: RunOutcome = RunOutcome.RUNNING
    detail: str = ""

    @classmethod
    def of(cls, run: ScheduledRun, *, task_id: str, description: str) -> ScheduledRunEvent:
        """``run`` of the occurrence ``task_id``, as it stands now."""
        return cls(
            task_id=task_id,
            description=description,
            session_id=run.session_id,
            run_id=run.run_id if run.session_id else "",
            fired_at=run.fired_at,
            outcome=run.outcome,
            detail=run.detail,
        )

    @property
    def succeeded(self) -> bool:
        return self.outcome is RunOutcome.SUCCEEDED


__all__ = ["ScheduledRunEvent"]
