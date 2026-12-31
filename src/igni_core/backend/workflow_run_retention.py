"""How many workflow runs a session keeps: the newest, up to :data:`WORKFLOW_RUNS_KEPT`.

:class:`WorkflowRunRetention` makes room before a run starts: the events
of the oldest ended runs leave the session's log, so the log, and every
read of it, stays bounded however many runs a session has had.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from igni_core.backend.schemas_workflow_runs import WORKFLOW_RUNS_KEPT
from igni_core.core.session.event_log_schema import SessionEvent, WorkflowEventEntry

if TYPE_CHECKING:
    from igni_core.core.session.core import Session


class WorkflowRunRetention:
    """Drops the oldest runs' events from a session's log, live runs never."""

    def __init__(self, kept: int = WORKFLOW_RUNS_KEPT) -> None:
        self._kept = kept

    def make_room(self, session: Session, live: set[str]) -> list[str]:
        """Leave room for one more run; the runs dropped. ``live`` are those that have not ended."""
        order: list[str] = []
        for entry in session.event_log:
            if isinstance(entry, WorkflowEventEntry):
                run_id = entry.payload.workflow_run_id
                if run_id not in order:
                    order.append(run_id)
        surplus = len(order) - (self._kept - 1)
        doomed = {run_id for run_id in order if run_id not in live}
        oldest = [run_id for run_id in order if run_id in doomed][: max(surplus, 0)]
        if not oldest:
            return []
        gone = set(oldest)

        def doomed_entry(entry: SessionEvent) -> bool:
            return isinstance(entry, WorkflowEventEntry) and entry.payload.workflow_run_id in gone

        session.event_log_store.drop(doomed_entry)
        return oldest


__all__ = ["WorkflowRunRetention"]
