"""Reading a session's workflow runs back: one run, the list, the events after a point.

A live run is read from its own records (:attr:`WorkflowRun.records`),
everything it has published in this process; an ended run, or one an
earlier igni started, from the session's event log, where every record
was appended as it was pushed. Both carry ``run_seq``, so a client that
reads and then follows the pushes sees each event once.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from igni_core.backend.schemas_workflow_events import WorkflowEventRecord
from igni_core.backend.schemas_workflow_runs import (
    EVENTS_PER_PAGE,
    WorkflowEventsPage,
    WorkflowEventsRequest,
    WorkflowRunDetail,
    WorkflowRunSummary,
)
from igni_core.backend.schemas_workflows import WorkflowRunIdentity, WorkflowRunPhase
from igni_core.backend.workflow_run_fold import WorkflowRunFold
from igni_core.backend.workflow_run_registry import WorkflowRunRegistry
from igni_core.core.session.event_log_schema import WorkflowEventEntry

if TYPE_CHECKING:
    from igni_core.core.session.core import Session


class WorkflowRunNotFoundError(LookupError):
    """The session has no workflow run by that id."""

    def __init__(self, workflow_run_id: str) -> None:
        super().__init__(f"this session has no workflow run {workflow_run_id!r}")


class _RunRecords:
    """One run's records, oldest first, and its phase while it is live here."""

    def __init__(
        self,
        identity: WorkflowRunIdentity,
        records: list[WorkflowEventRecord],
        *,
        live: WorkflowRunPhase | None = None,
        started_at: int = 0,
    ) -> None:
        self.identity = identity
        self.records = self._numbered(records)
        self.live = live
        self._started_at = started_at

    @property
    def last_seq(self) -> int:
        return self.records[-1].run_seq if self.records else 0

    @staticmethod
    def _numbered(records: list[WorkflowEventRecord]) -> list[WorkflowEventRecord]:
        """``records`` with ``run_seq`` set: a run an older igni logged is numbered in order."""
        if all(record.run_seq for record in records):
            return records
        return [
            record.model_copy(update={"run_seq": index})
            for index, record in enumerate(records, start=1)
        ]

    def fold(self) -> WorkflowRunFold:
        fold = WorkflowRunFold(
            self.identity.workflow_run_id, self.identity.name, started_at=self._started_at
        )
        for record in self.records:
            fold.add(record)
        return fold


class WorkflowRunReader:
    """Reads the workflow runs of a session from the live registry and the session's log."""

    def __init__(self, registry: WorkflowRunRegistry) -> None:
        self._registry = registry

    def get(self, session: Session, workflow_run_id: str) -> WorkflowRunDetail:
        """The run as far as it has gone; raises :class:`WorkflowRunNotFoundError`."""
        run = self._find(session, workflow_run_id)
        return run.fold().detail(run.live)

    def records(self, session: Session, workflow_run_id: str) -> list[WorkflowEventRecord]:
        """Every record of the run; none when the session has none."""
        run = self._all(session).get(workflow_run_id)
        return run.records if run is not None else []

    def runs(self, session: Session) -> list[WorkflowRunSummary]:
        """The session's runs, newest first."""
        runs = self._all(session)
        summaries = [run.fold().summary(run.live) for run in runs.values()]
        # Newest first by start; among equal starts the later-started stays first.
        ordered = sorted(enumerate(summaries), key=lambda pair: (pair[1].started_at, pair[0]))
        return [summary for _, summary in reversed(ordered)]

    def events(self, session: Session, request: WorkflowEventsRequest) -> WorkflowEventsPage:
        """The run's events after ``request.since``, at most :data:`EVENTS_PER_PAGE`."""
        run = self._find(session, request.workflow_run_id)
        later = [record for record in run.records if record.run_seq > request.since]
        page = later[:EVENTS_PER_PAGE]
        fold = run.fold()
        return WorkflowEventsPage(
            workflow_run_id=request.workflow_run_id,
            events=page,
            state=fold.state(run.live),
            last_seq=run.last_seq,
            more=len(later) > len(page),
        )

    def _find(self, session: Session, workflow_run_id: str) -> _RunRecords:
        run = self._all(session).get(workflow_run_id)
        if run is None:
            raise WorkflowRunNotFoundError(workflow_run_id)
        return run

    def _all(self, session: Session) -> dict[str, _RunRecords]:
        """Every run of ``session`` by id, in the order each first appears."""
        logged: dict[str, list[WorkflowEventRecord]] = {}
        for entry in session.event_log:
            if isinstance(entry, WorkflowEventEntry):
                logged.setdefault(entry.payload.workflow_run_id, []).append(entry.payload)
        runs = {
            run_id: _RunRecords(
                WorkflowRunIdentity(workflow_run_id=run_id, name=records[0].name), records
            )
            for run_id, records in logged.items()
        }
        for live in self._registry.live():
            # A live run reads its own records, the first not yet in too: the
            # log holds fewer if the backend moved to another chat meanwhile.
            if live.session_id == session.session_id:
                runs[live.identity.workflow_run_id] = _RunRecords(
                    live.identity, live.records, live=live.phase, started_at=live.started_at
                )
        return runs


__all__ = ["WorkflowRunNotFoundError", "WorkflowRunReader"]
