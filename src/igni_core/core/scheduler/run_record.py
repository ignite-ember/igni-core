"""One run of a scheduled task: the line its task keeps after the session is gone."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from pydantic import BaseModel, Field, computed_field

from igni_core.core.scheduler.run_mode import TaskRunMode
from igni_core.core.scheduler.run_outcome import RunOutcome


class ScheduledRun(BaseModel):
    """One firing of a scheduled task, its session, and how it ended."""

    run_id: str = Field(description="The run's id.")
    task_id: str = Field(
        description="The task the run belongs to: its `series_id`, shared by every occurrence."
    )
    occurrence_id: str = Field(description="The `id` of the occurrence that fired.")
    session_id: str = Field(description="The session the run ran in; open it to watch the run.")
    title: str = Field(default="", description="The run session's title.")
    fired_at: datetime = Field(description="When the run started, as a UTC instant.")
    ended_at: datetime | None = Field(
        default=None, description="When the run ended, as a UTC instant; null until it has."
    )
    outcome: RunOutcome = Field(default=RunOutcome.RUNNING, description="Where the run stands.")
    detail: str = Field(
        default="", description="Why it failed or gave up, or its answer's opening; for the person."
    )
    input_tokens: int = Field(default=0, description="Tokens sent to the model over the run.")
    output_tokens: int = Field(default=0, description="Tokens the model produced over the run.")
    mode: TaskRunMode = Field(
        default=TaskRunMode.ASK, description="The run mode the task asked for when it fired."
    )
    effective_mode: str = Field(
        default="", description="The permission mode the run's session actually ran in."
    )
    clamped: bool = Field(
        default=False,
        description="True when the organisation's policy made the run stricter than its task asked.",
    )
    give_up_at: datetime | None = Field(
        default=None,
        description="While waiting on an approval: when the run gives up, as a UTC instant.",
    )
    session_deleted: bool = Field(
        default=False,
        description="True once the run's session was deleted to keep the task's last runs only.",
    )
    attempt: int = Field(default=0, description="0 for a task's own run; 1 and on for a retry.")
    retry_of: str = Field(
        default="",
        description="The `run_id` of the failed run this one tried again; empty if none.",
    )
    workflow_run_id: str = Field(
        default="",
        description="For a task that starts a workflow: the run's `workflow_run_id` in its session.",
    )
    secrets: list[str] | None = Field(
        default=None,
        description="The names of the only secrets the run's shell commands got; null for all "
        "the VM held. Never a value.",
    )

    @classmethod
    def fire(
        cls,
        *,
        task_id: str,
        occurrence_id: str,
        session_id: str,
        title: str,
        mode: TaskRunMode,
        now: datetime | None = None,
        attempt: int = 0,
        retry_of: str = "",
        secrets: list[str] | None = None,
    ) -> ScheduledRun:
        """A run starting now, in ``session_id``."""
        return cls(
            run_id=f"run-{uuid.uuid4().hex[:12]}",
            task_id=task_id,
            occurrence_id=occurrence_id,
            session_id=session_id,
            title=title,
            fired_at=now or datetime.now(UTC),
            mode=mode,
            attempt=attempt,
            retry_of=retry_of,
            secrets=secrets,
        )

    @computed_field(  # type: ignore[prop-decorator]
        description="How long the run took, in seconds; so far, while it has not ended."
    )
    @property
    def duration_seconds(self) -> float:
        end = self.ended_at or datetime.now(UTC)
        return max(0.0, (end - self.fired_at).total_seconds())

    @computed_field(  # type: ignore[prop-decorator]
        description="Every token the run spent: `input_tokens` plus `output_tokens`."
    )
    @property
    def tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    def ended(
        self, outcome: RunOutcome, detail: str = "", now: datetime | None = None
    ) -> ScheduledRun:
        """This run, over, as ``outcome``."""
        return self.model_copy(
            update={
                "outcome": outcome,
                "detail": detail,
                "ended_at": now or datetime.now(UTC),
                "give_up_at": None,
            }
        )


__all__ = ["ScheduledRun"]
