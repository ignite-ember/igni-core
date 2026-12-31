"""One workflow run's records folded into the report a client reads.

:class:`WorkflowRunFold` replays a run's ``workflow_event`` records in
order, the way a window following the pushes draws its card, and says
where the run stands: its phases, its ``agent()`` calls, its log lines
and how it ended.
"""

from __future__ import annotations

from collections.abc import Callable

from pydantic import ValidationError

from igni_core.backend.schemas_workflow_events import (
    WorkflowAttentionPayload,
    WorkflowEventRecord,
    WorkflowOpenWait,
    WorkflowUncertainStep,
)
from igni_core.backend.schemas_workflow_runs import (
    WorkflowAgentCall,
    WorkflowAgentCallState,
    WorkflowLogLine,
    WorkflowPhaseProgress,
    WorkflowPhaseState,
    WorkflowRunDetail,
    WorkflowRunState,
    WorkflowRunSummary,
)
from igni_core.backend.schemas_workflows import WorkflowRunPhase
from igni_core.protocol.json_value import WireJson

_PHASE_STATES: dict[str, WorkflowPhaseState] = {
    "completed": "completed",
    "failed": "failed",
    "cancelled": "cancelled",
}
_CALL_STATES: dict[str, WorkflowAgentCallState] = {
    "completed": "completed",
    "failed": "failed",
    "timeout": "timeout",
}
_END_STATES: dict[str, WorkflowRunState] = {
    "completed": "completed",
    "failed": "failed",
    "cancelled": "cancelled",
}


def _text(payload: dict[str, WireJson], key: str) -> str:
    value = payload.get(key)
    return value if isinstance(value, str) else ""


def _optional_text(payload: dict[str, WireJson], key: str) -> str | None:
    value = payload.get(key)
    return value if isinstance(value, str) else None


def _number(payload: dict[str, WireJson], key: str) -> int | None:
    value = payload.get(key)
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return int(value)


class WorkflowRunFold:
    """The state of one run after its records, replayed in order."""

    def __init__(self, workflow_run_id: str, name: str, *, started_at: int = 0) -> None:
        self._run_id = workflow_run_id
        self._name = name
        self._args: dict[str, WireJson] = {}
        self._retry_of = ""
        self._secrets: list[str] | None = None
        self._started_at = started_at
        self._first_record = True
        self._ended_at: int | None = None
        self._ended: WorkflowRunState | None = None
        self._result: WireJson = None
        self._error = ""
        self._duration_ms: int | None = None
        self._phases: dict[str, WorkflowPhaseProgress] = {}
        self._calls: dict[str, WorkflowAgentCall] = {}
        self._logs: list[WorkflowLogLine] = []
        self._durable = False
        self._needs_attention = False
        self._uncertain: list[WorkflowUncertainStep] = []
        self._waiting = False
        self._waits: dict[str, WorkflowOpenWait] = {}
        self._last_seq = 0
        self._apply: dict[str, Callable[[WorkflowEventRecord], None]] = {
            "workflow_started": self._started,
            "phase_started": self._phase_started,
            "phase_completed": self._phase_completed,
            "agent_started": self._agent_started,
            "agent_completed": self._agent_completed,
            "log": self._log,
            "workflow_completed": self._finished,
            "workflow_failed": self._failed,
            "workflow_needs_attention": self._stopped_for_attention,
            "workflow_resumed": self._resumed,
            "workflow_waiting": self._put_away,
            "workflow_wait_opened": self._wait_opened,
            "workflow_wait_resolved": self._wait_resolved,
        }

    def add(self, record: WorkflowEventRecord) -> None:
        """Take one more record of the run into account."""
        if self._first_record:
            # The first record dates the run; before it, its admission does.
            self._started_at = record.ts
            self._first_record = False
        self._last_seq = max(self._last_seq, record.run_seq)
        apply = self._apply.get(record.type)
        if apply is not None:
            apply(record)

    @property
    def ended(self) -> bool:
        """Whether the run's last record says it ended."""
        return self._ended is not None

    def state(self, live: WorkflowRunPhase | None) -> WorkflowRunState:
        """Where the run stands; ``live`` is its phase when its process is still going here."""
        if self._ended is not None:
            return self._ended
        if live is WorkflowRunPhase.CANCELLING:
            return "cancelling"
        if live is not None:
            return "running"
        if self._needs_attention:
            return "needs_attention"
        if self._waiting:
            return "waiting"
        # A durable run igni stopped under is continued, here or by the igni that has it.
        return "running" if self._durable else "interrupted"

    def summary(self, live: WorkflowRunPhase | None) -> WorkflowRunSummary:
        return self.detail(live).to_summary()

    def detail(self, live: WorkflowRunPhase | None) -> WorkflowRunDetail:
        state = self.state(live)
        return WorkflowRunDetail(
            workflow_run_id=self._run_id,
            name=self._name,
            state=state,
            started_at=self._started_at,
            ended_at=self._ended_at,
            current_phase=(
                self._current_phase() if state in ("running", "cancelling", "waiting") else None
            ),
            last_seq=self._last_seq,
            retry_of=self._retry_of,
            args=self._args,
            secrets=self._secrets,
            phases=[phase.model_copy() for phase in self._phases.values()],
            agent_calls=[call.model_copy() for call in self._calls.values()],
            logs=list(self._logs),
            result=self._result,
            error=self._error,
            durable=self._durable,
            uncertain=list(self._uncertain),
            waits=[] if self._ended is not None else list(self._waits.values()),
            duration_ms=self._duration_ms,
        )

    def _current_phase(self) -> str | None:
        running = [p for p in self._phases.values() if p.state == "running"]
        return running[-1].title if running else None

    # ── One handler per record type ──

    def _started(self, record: WorkflowEventRecord) -> None:
        args = record.payload.get("args")
        if isinstance(args, dict):
            self._args = args
        self._retry_of = _text(record.payload, "retry_of")
        self._durable = record.payload.get("durable") is True
        secrets = record.payload.get("secrets")
        if isinstance(secrets, list) and all(isinstance(name, str) for name in secrets):
            self._secrets = [str(name) for name in secrets]

    def _phase_started(self, record: WorkflowEventRecord) -> None:
        phase_id = _text(record.payload, "phase_id")
        self._phases[phase_id] = WorkflowPhaseProgress(
            phase_id=phase_id,
            title=_text(record.payload, "title"),
            state="running",
            started_at=record.ts,
        )

    def _phase_completed(self, record: WorkflowEventRecord) -> None:
        phase = self._phases.get(_text(record.payload, "phase_id"))
        if phase is None:
            return
        phase.state = _PHASE_STATES.get(_text(record.payload, "status"), "completed")
        phase.ended_at = record.ts
        phase.duration_ms = _number(record.payload, "duration_ms")

    def _agent_started(self, record: WorkflowEventRecord) -> None:
        call_id = _text(record.payload, "id")
        self._calls[call_id] = WorkflowAgentCall(
            id=call_id,
            label=_text(record.payload, "label") or "agent",
            agent=_optional_text(record.payload, "agent"),
            phase_id=_optional_text(record.payload, "phase_id"),
            state="running",
            started_at=record.ts,
            prompt_preview=_text(record.payload, "prompt_preview"),
        )

    def _agent_completed(self, record: WorkflowEventRecord) -> None:
        call = self._calls.get(_text(record.payload, "id"))
        if call is None:
            return
        call.state = _CALL_STATES.get(_text(record.payload, "status"), "failed")
        call.ended_at = record.ts
        call.duration_ms = _number(record.payload, "duration_ms")
        call.result = _text(record.payload, "result")
        call.result_truncated = record.payload.get("result_truncated") is True
        call.error = _text(record.payload, "error")

    def _log(self, record: WorkflowEventRecord) -> None:
        self._logs.append(
            WorkflowLogLine(
                ts=record.ts,
                text=_text(record.payload, "text"),
                phase_id=_optional_text(record.payload, "phase_id"),
            )
        )

    def _finished(self, record: WorkflowEventRecord) -> None:
        self._end(record, _END_STATES.get(_text(record.payload, "status"), "completed"))
        self._result = record.payload.get("result")

    def _failed(self, record: WorkflowEventRecord) -> None:
        self._end(record, "failed")
        self._error = _text(record.payload, "error")

    def _stopped_for_attention(self, record: WorkflowEventRecord) -> None:
        self._needs_attention = True
        try:
            stopped = WorkflowAttentionPayload.model_validate(record.payload)
        except ValidationError:
            return
        self._error = stopped.reason
        self._uncertain = stopped.steps

    def _put_away(self, record: WorkflowEventRecord) -> None:
        self._waiting = True

    def _wait_opened(self, record: WorkflowEventRecord) -> None:
        try:
            wait = WorkflowOpenWait.model_validate(record.payload)
        except ValidationError:
            return
        self._waits[wait.key] = wait

    def _wait_resolved(self, record: WorkflowEventRecord) -> None:
        self._waiting = False
        self._waits.pop(_text(record.payload, "key"), None)

    def _resumed(self, record: WorkflowEventRecord) -> None:
        """The run goes on: what its last stop said of it no longer holds."""
        self._ended = None
        self._ended_at = None
        self._duration_ms = None
        self._error = ""
        self._needs_attention = False
        self._waiting = False
        self._uncertain = []
        for phase in self._phases.values():
            # Only the run's own end fails a phase, and that end is taken back.
            if phase.state == "failed":
                phase.state = "running"
                phase.ended_at = None
                phase.duration_ms = None

    def _end(self, record: WorkflowEventRecord, state: WorkflowRunState) -> None:
        self._ended = state
        self._ended_at = record.ts
        self._duration_ms = _number(record.payload, "duration_ms")
        if self._duration_ms is None and self._started_at:
            self._duration_ms = record.ts - self._started_at


__all__ = ["WorkflowRunFold"]
