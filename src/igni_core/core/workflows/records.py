"""The shapes of a durable workflow run and of its steps."""

from __future__ import annotations

import hashlib
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from igni_core.core.sandbox_approvals.enums import ApprovalsMode
from igni_core.core.workflows.waits import WAIT_KINDS

#: How a durable run is recorded and replayed. An igni that reads another
#: number leaves the run alone: raise it when a replay of an older run would
#: name its steps, or hand it its results, any differently.
FORMAT_VERSION = 1

#: The most one step's result may take, as JSON.
MAX_RESULT_BYTES = 1024 * 1024

#: How many times a step cut off with ``onInterrupted: 'rerun'`` is run again
#: before a person is asked: a step that takes igni down with it must not do
#: so for ever.
MAX_ATTEMPTS = 5


class DurableRunState(StrEnum):
    """Where a durable run stands, as its row says."""

    #: A step is working, or igni stopped while one was.
    RUNNING = "running"
    #: Only waits are open, and no process runs.
    WAITING = "waiting"
    #: igni cannot continue it safely by itself.
    NEEDS_ATTENTION = "needs_attention"
    FAILED = "failed"
    COMPLETED = "completed"
    CANCELLED = "cancelled"

    @property
    def has_ended(self) -> bool:
        """Whether nothing continues the run by itself any more."""
        return self in (self.FAILED, self.COMPLETED, self.CANCELLED)


class StepState(StrEnum):
    """Where a step stands."""

    #: Its work began, and no result was kept: it may or may not have happened.
    STARTED = "started"
    COMPLETED = "completed"
    FAILED = "failed"
    #: To be worked again the next time the script reaches it.
    AGAIN = "again"

    @property
    def has_outcome(self) -> bool:
        return self in (self.COMPLETED, self.FAILED)


class StepError(BaseModel):
    """Why a step failed, with all the script can tell from the error."""

    message: str
    retryable: bool = False
    timed_out: bool = False


class StepStart(BaseModel):
    """One step as the script's runtime announces it."""

    model_config = ConfigDict(extra="ignore")

    name: str = Field(min_length=1)
    kind: str
    fingerprint: str
    label: str = ""
    on_interrupted: Literal["ask", "rerun"] = "ask"


class StepCall(BaseModel):
    """One try of a step, by the id its call and its events carry."""

    name: str
    call_id: str

    @classmethod
    def of(cls, name: str, attempt: int) -> StepCall:
        return cls(name=name, call_id=name if attempt == 1 else f"{name}#{attempt}")

    @property
    def attempt(self) -> int:
        """Which try it is, from 1."""
        number = self.call_id.removeprefix(self.name).removeprefix("#")
        return int(number) if number.isdigit() else 1

    def earlier(self) -> list[str]:
        """The ids of the tries before this one."""
        return [StepCall.of(self.name, attempt).call_id for attempt in range(1, self.attempt)]


class StepRecord(StepStart):
    """One step of a durable run."""

    state: StepState
    result: JsonValue = None
    error: StepError | None = None
    #: Which try this is, from 1.
    attempt: int = 1
    #: The step's place in the order results reached the script; 0 without an outcome.
    order: int = 0
    started_at: int = 0
    finished_at: int | None = None

    @property
    def call_id(self) -> str:
        """The id its events carry: one per try, so each is a card of its own."""
        return StepCall.of(self.name, self.attempt).call_id

    @property
    def is_waiting(self) -> bool:
        """Whether it waits, for a person or a time, and does no work."""
        return self.state is StepState.STARTED and self.kind in WAIT_KINDS

    @property
    def is_uncertain(self) -> bool:
        """Cut off, and only a person can say whether it may be worked again."""
        return (self.state is StepState.STARTED and not self.is_waiting) and (
            self.on_interrupted != "rerun" or self.attempt >= MAX_ATTEMPTS
        )


class KeptOutcome(BaseModel):
    """Where an outcome stands among its run's, and when it was kept."""

    order: int
    at: int


class DurableRun(BaseModel):
    """One durable run: what it runs, and where it stands."""

    workflow_run_id: str
    session_id: str
    name: str
    #: The script as it was when the run started; a later edit does not reach the run.
    script: str
    script_hash: str
    format_version: int = FORMAT_VERSION
    args: dict[str, JsonValue] = Field(default_factory=dict)
    state: DurableRunState = DurableRunState.RUNNING
    #: Why it needs attention.
    detail: str = ""
    #: The step whose failure ended a failed run; empty for an error of the script's own.
    failed_step: str = ""
    approvals: ApprovalsMode | None = None
    #: The names of the only secrets it gets, never a value; ``None`` for all.
    secrets: list[str] | None = None
    retry_of: str = ""
    #: Raised by every continuation: a write with an older one is refused.
    claim: int = 1
    #: The igni working on it (:mod:`.owner`); empty when none is.
    owner: str = ""
    #: Moved while its owner is alive.
    heartbeat: int = 0
    started_at: int
    ended_at: int | None = None

    @classmethod
    def new(
        cls,
        *,
        workflow_run_id: str,
        session_id: str,
        name: str,
        script: str,
        args: dict[str, JsonValue],
        started_at: int,
        approvals: ApprovalsMode | None = None,
        secrets: list[str] | None = None,
        retry_of: str = "",
    ) -> DurableRun:
        """A run that starts now, of ``script`` as it is now."""
        return cls(
            workflow_run_id=workflow_run_id,
            session_id=session_id,
            name=name,
            script=script,
            script_hash=cls.hash_of(script),
            args=args,
            approvals=approvals,
            secrets=secrets,
            retry_of=retry_of,
            started_at=started_at,
        )

    @staticmethod
    def hash_of(script: str) -> str:
        return hashlib.sha256(script.encode("utf-8")).hexdigest()

    @property
    def is_readable(self) -> bool:
        """Whether this igni can replay it."""
        return self.format_version == FORMAT_VERSION and self.script_hash == self.hash_of(
            self.script
        )


__all__ = [
    "FORMAT_VERSION",
    "MAX_ATTEMPTS",
    "MAX_RESULT_BYTES",
    "DurableRun",
    "DurableRunState",
    "KeptOutcome",
    "StepCall",
    "StepError",
    "StepRecord",
    "StepStart",
    "StepState",
]
