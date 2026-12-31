"""What a client reads back about a session's workflow runs.

The RPC contracts of ``GET_WORKFLOW_RUN``, ``LIST_WORKFLOW_RUNS`` and
``LIST_WORKFLOW_EVENTS``: the arguments each takes and the report each
returns. A report is folded from the run's own ``workflow_event``
records (:class:`~igni_core.backend.workflow_run_fold.WorkflowRunFold`),
so what a client reads is what a client following the pushes would
have drawn.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from igni_core.backend.schemas_workflow_events import (
    WorkflowEventRecord,
    WorkflowOpenWait,
    WorkflowUncertainStep,
)
from igni_core.core.sandbox_approvals.enums import ApprovalsMode
from igni_core.protocol.json_value import WireJson

#: Where a run stands, as a client reads it.
WorkflowRunState = Literal[
    "running",
    "cancelling",
    "waiting",
    "needs_attention",
    "completed",
    "failed",
    "cancelled",
    "interrupted",
]

#: The states after which a run records nothing more.
ENDED_STATES: frozenset[str] = frozenset({"completed", "failed", "cancelled", "interrupted"})

#: The states a run may be tried again from.
RETRYABLE_STATES: frozenset[str] = frozenset({"failed", "cancelled", "interrupted"})

#: Where one phase of a run stands.
WorkflowPhaseState = Literal["running", "completed", "failed", "cancelled"]

#: Where one ``agent()`` call of a run stands.
WorkflowAgentCallState = Literal["running", "completed", "failed", "timeout"]

#: How many runs a session keeps: starting one more drops the oldest's events.
WORKFLOW_RUNS_KEPT = 50
#: How many ``log`` lines one run keeps; later ones are pushed live but not kept.
LOG_LINES_KEPT = 2000
#: The most events one ``list_workflow_events`` returns; ``more`` says when others follow.
EVENTS_PER_PAGE = 1000


class _WorkflowRunArgs(BaseModel):
    """Arguments of a workflow-run read; keys the model doesn't name (``session_id``) are ignored."""

    model_config = ConfigDict(extra="ignore", coerce_numbers_to_str=True)


class WorkflowRunGetRequest(_WorkflowRunArgs):
    """Arguments for reading one workflow run."""

    workflow_run_id: str = Field(min_length=1, description="Id of the workflow run to read.")


class WorkflowRetryRequest(_WorkflowRunArgs):
    """Arguments for running an ended workflow run again from the top."""

    workflow_run_id: str = Field(min_length=1, description="Id of the run to try again.")
    approvals: ApprovalsMode | None = Field(
        default=None,
        description="The new run's approvals policy, as `run_workflow` takes it; a run does not "
        "keep its own, so omit it to run in the session's mode.",
    )


class WorkflowStepDecision(BaseModel):
    """What a person says about a step igni stopped during."""

    model_config = ConfigDict(extra="forbid")

    step: str = Field(min_length=1, description="The step's `name`, from the run's `uncertain`.")
    action: Literal["rerun", "finished"] = Field(
        description="`rerun` works the step again; `finished` says it did happen, with `result` "
        "as what it came to."
    )
    result: WireJson = Field(
        default=None,
        description="What the step came to, given to the workflow as its result; for `finished`.",
    )


class WorkflowResumeRequest(_WorkflowRunArgs):
    """Arguments for continuing a durable workflow run."""

    workflow_run_id: str = Field(min_length=1, description="Id of the run to continue.")
    steps: list[WorkflowStepDecision] = Field(
        default_factory=list,
        description="One decision for each step in the run's `uncertain`; omit when it has none.",
    )


class WorkflowRunListRequest(_WorkflowRunArgs):
    """``LIST_WORKFLOW_RUNS`` params: none (``session_id`` and the like are ignored)."""


class WorkflowEventsRequest(_WorkflowRunArgs):
    """Arguments for reading a workflow run's events after a point."""

    workflow_run_id: str = Field(min_length=1, description="Id of the workflow run.")
    since: int = Field(
        default=0,
        ge=0,
        description=(
            "The `run_seq` of the last event already seen: only later events are returned. "
            "`0` (the default) reads from the first."
        ),
    )


class WorkflowPhaseProgress(BaseModel):
    """One phase a run has entered."""

    model_config = ConfigDict(extra="forbid")

    phase_id: str = Field(description="The phase's id within the run.")
    title: str = Field(description="The phase's title, as the workflow named it.")
    state: WorkflowPhaseState = Field(description="Where the phase stands.")
    started_at: int = Field(description="When it started, in Unix epoch milliseconds.")
    ended_at: int | None = Field(
        default=None, description="When it ended, in Unix epoch milliseconds; null while running."
    )
    duration_ms: int | None = Field(
        default=None, description="How long it took, in milliseconds; null while running."
    )


class WorkflowAgentCall(BaseModel):
    """One ``agent()`` call a run made."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(description="The call's id within the run.")
    label: str = Field(description="The workflow's own name for the call (`agent` when unnamed).")
    agent: str | None = Field(
        default=None, description="The agent the call ran as; null for igni's main team."
    )
    phase_id: str | None = Field(
        default=None, description="The phase the call was made in; null outside any phase."
    )
    state: WorkflowAgentCallState = Field(description="Where the call stands.")
    started_at: int = Field(description="When it started, in Unix epoch milliseconds.")
    ended_at: int | None = Field(
        default=None, description="When it ended, in Unix epoch milliseconds; null while running."
    )
    duration_ms: int | None = Field(
        default=None, description="How long it took, in milliseconds; null while running."
    )
    prompt_preview: str = Field(
        default="", description="The call's prompt cut at 240 characters; empty when not text."
    )
    result: str = Field(
        default="",
        description=(
            "A completed call's answer as text (JSON for a non-string answer), cut at 240 "
            "characters; empty otherwise."
        ),
    )
    result_truncated: bool = Field(default=False, description="Whether `result` was cut short.")
    error: str = Field(default="", description="Why a failed or timed-out call failed.")


class WorkflowLogLine(BaseModel):
    """One line a run wrote with ``log()`` (or ``console.log``)."""

    model_config = ConfigDict(extra="forbid")

    ts: int = Field(description="When it was written, in Unix epoch milliseconds.")
    text: str = Field(description="The line.")
    phase_id: str | None = Field(
        default=None, description="The phase it was written in; null outside any phase."
    )


class WorkflowRunSummary(BaseModel):
    """One workflow run of the session, in brief."""

    model_config = ConfigDict(extra="forbid")

    workflow_run_id: str = Field(description="Id of the run.")
    name: str = Field(description="Name of the workflow.")
    state: WorkflowRunState = Field(
        description=(
            "Where the run stands: `running`; `cancelling` once asked to stop; `waiting` while "
            "a durable run is put away until a question it asked is answered or a time comes "
            "(`list_workflow_waits`); `completed`, "
            "`failed` or `cancelled` once it ended; `interrupted` when igni stopped (a "
            "restart, a VM put away) before the run reported an end. A durable run is not "
            "interrupted: igni continues it, or it is `needs_attention` until a person "
            "decides (`resume_workflow_run`)."
        )
    )
    started_at: int = Field(description="When it started, in Unix epoch milliseconds.")
    ended_at: int | None = Field(
        default=None,
        description="When it ended, in Unix epoch milliseconds; null while it runs or when "
        "it was interrupted.",
    )
    current_phase: str | None = Field(
        default=None,
        description="Title of the phase it is in; null outside any phase or once ended.",
    )
    last_seq: int = Field(
        description="`run_seq` of the run's latest event: follow from here for what comes next."
    )
    retry_of: str = Field(
        default="",
        description="The `workflow_run_id` of the run this one tries again (`retry_workflow_run`); "
        "empty for a first run.",
    )


class WorkflowRunDetail(WorkflowRunSummary):
    """One workflow run of the session, as far as it has gone."""

    args: dict[str, WireJson] = Field(description="The input the run was started with.")
    secrets: list[str] | None = Field(
        default=None,
        description="The names of the only secrets the run's shell commands got; null for every "
        "secret the VM held. A retry keeps them. Never a value.",
    )
    phases: list[WorkflowPhaseProgress] = Field(description="The phases it entered, in order.")
    agent_calls: list[WorkflowAgentCall] = Field(
        description="Its `agent()` calls, in the order they started."
    )
    logs: list[WorkflowLogLine] = Field(description="The lines it logged, in order.")
    result: WireJson = Field(
        default=None, description="What a completed run returned; null otherwise."
    )
    error: str = Field(
        default="",
        description="Why a failed run failed, or why a run needs attention; empty otherwise.",
    )
    durable: bool = Field(
        default=False,
        description="Whether igni keeps the run's steps, so it can be continued "
        "(`resume_workflow_run`) instead of tried again from the top.",
    )
    uncertain: list[WorkflowUncertainStep] = Field(
        default_factory=list,
        description="The steps a run that needs attention was stopped during: each may or may "
        "not have happened, and `resume_workflow_run` takes a decision about it.",
    )
    waits: list[WorkflowOpenWait] = Field(
        default_factory=list,
        description="The questions and times it waits for now; `list_workflow_waits` has each "
        "question's whole text, and `answer_workflow_ask` answers one.",
    )
    duration_ms: int | None = Field(
        default=None, description="How long it ran, in milliseconds; null until it ended."
    )

    def to_summary(self) -> WorkflowRunSummary:
        """The run in brief."""
        return WorkflowRunSummary(
            workflow_run_id=self.workflow_run_id,
            name=self.name,
            state=self.state,
            started_at=self.started_at,
            ended_at=self.ended_at,
            current_phase=self.current_phase,
            last_seq=self.last_seq,
            retry_of=self.retry_of,
        )


class WorkflowEventsPage(BaseModel):
    """A run's events after a point, oldest first."""

    model_config = ConfigDict(extra="forbid")

    workflow_run_id: str = Field(description="Id of the run.")
    events: list[WorkflowEventRecord] = Field(
        description="The events after `since`, oldest first, as the `workflow_event` push carried them."
    )
    state: WorkflowRunState = Field(description="Where the run stands now.")
    last_seq: int = Field(description="`run_seq` of the run's latest event.")
    more: bool = Field(
        description="Whether events after the last one returned are left: read again from it."
    )


__all__ = [
    "ENDED_STATES",
    "EVENTS_PER_PAGE",
    "LOG_LINES_KEPT",
    "WORKFLOW_RUNS_KEPT",
    "WorkflowAgentCall",
    "WorkflowAgentCallState",
    "WorkflowEventsPage",
    "WorkflowEventsRequest",
    "WorkflowLogLine",
    "WorkflowPhaseProgress",
    "WorkflowPhaseState",
    "WorkflowResumeRequest",
    "WorkflowRunDetail",
    "WorkflowRunGetRequest",
    "WorkflowRunListRequest",
    "WorkflowRunState",
    "WorkflowRunSummary",
    "WorkflowStepDecision",
]
