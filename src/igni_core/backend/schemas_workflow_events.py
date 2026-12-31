"""The wire protocol between the backend and ``workflow_runtime.mjs``.

Three directions:

1. **Stdout** — one JSON line per event. The four types the backend acts
   on are classes in the :data:`WorkflowRuntimeEvent` tagged union; every
   other type (``phase_*``, ``agent_*``, ``parallel_*``, ``pipeline_*``,
   ``log``) is a :class:`WorkflowProgressEvent`, carried untouched to the
   frontend. :class:`WorkflowRuntimeEventReader` parses a line into one.
2. **Stdin** — :class:`WorkflowCancelCommand`,
   :class:`AgentResponseMessage` and, for a durable run,
   :class:`WorkflowReplayMessage` first.
3. **Session log and push** — :class:`WorkflowEventRecord`, the one
   shape both receive.

Forwarded payloads dump with ``exclude_unset=True`` and keep unknown keys
(``extra="allow"``), so the frontend gets exactly the keys the runtime sent.
"""

from __future__ import annotations

import time
from typing import Annotated, Any, ClassVar, Generic, Literal, TypeVar

from pydantic import (
    BaseModel,
    ConfigDict,
    Discriminator,
    Field,
    Tag,
    TypeAdapter,
    ValidationError,
    ValidatorFunctionWrapHandler,
    model_validator,
)

from igni_core.backend.schemas_workflows import WorkflowMeta, WorkflowRunIdentity, WorkflowRunPhase
from igni_core.core.workflows.records import DurableRun, StepRecord, StepStart
from igni_core.core.workflows.waits import WaitRecord, WaitRequest
from igni_core.protocol.json_value import WireJson

#: Per-agent timeout. 10 minutes matches ClaudeCode's default for one-shot
#: agent calls; a workflow overrides it per call with ``timeoutSeconds``.
DEFAULT_AGENT_TIMEOUT_SECONDS = 600


# ── Stdout payloads ────────────────────────────────────────────────


class _RuntimePayload(BaseModel):
    """A payload the runtime wrote. Unknown keys are kept and forwarded."""

    model_config = ConfigDict(extra="allow")


PayloadT = TypeVar("PayloadT", bound=_RuntimePayload)


class WorkflowMetaPayload(_RuntimePayload):
    meta: WorkflowMeta
    path: str = ""


class AgentRequestPayload(_RuntimePayload):
    """An ``agent()`` call the script is blocked on until it gets a reply.

    ``rejected_because`` is set, instead of the event failing to parse, when
    the payload carries an ``id`` but some other field is malformed: the
    script is then answered with a refusal rather than left waiting.
    """

    model_config = ConfigDict(extra="allow", coerce_numbers_to_str=True, populate_by_name=True)

    id: str
    # What ``team.arun`` accepts as input that JSON can carry: the script may
    # pass a message dict or a list of them, not only a string.
    prompt: str | list[Any] | dict[str, Any] = ""
    # The script's own name for the call; JS passes ``null`` through, and the
    # backend never reads it.
    label: str | None = None
    phase: str | None = None
    timeout_seconds: int | float = DEFAULT_AGENT_TIMEOUT_SECONDS
    #: The pool agent to run the prompt as its task; ``None`` runs the main team.
    agent: str | None = None
    #: The JSON Schema the answer must match, as the provider's structured output.
    output_schema: dict[str, Any] | None = Field(default=None, alias="schema")
    #: ``fresh`` gives the call a session of its own, ``shared`` the run's; ``None`` picks.
    context: Literal["fresh", "shared"] | None = None
    #: What a durable run keeps of the call before it is worked; ``None`` in any other run.
    step: StepStart | None = None
    rejected_because: str | None = Field(default=None, exclude=True)

    @model_validator(mode="wrap")
    @classmethod
    def _keep_the_id(cls, data: Any, handler: ValidatorFunctionWrapHandler) -> Any:
        try:
            return handler(data)
        except ValidationError as exc:
            if not isinstance(data, dict) or "id" not in data:
                raise
            return cls.model_construct(id=str(data["id"]), rejected_because=str(exc))

    @property
    def timeout(self) -> float | None:
        """How long the call may work: ``None`` (no limit) when the script asked for ``<= 0``."""
        return self.timeout_seconds if self.timeout_seconds > 0 else None

    @property
    def fresh_context(self) -> bool:
        """Whether the call runs in a session of its own: by default when it names an agent."""
        if self.context is None:
            return self.agent is not None
        return self.context == "fresh"


class ToolRequestPayload(_RuntimePayload):
    """A ``tool()`` call the script is blocked on until it gets a reply.

    ``rejected_because`` is set, instead of the event failing to parse, when
    the payload carries an ``id`` but some other field is malformed.
    """

    model_config = ConfigDict(extra="allow", coerce_numbers_to_str=True)

    id: str
    name: str = Field(min_length=1)
    args: dict[str, Any] = Field(default_factory=dict)
    label: str | None = None
    #: What a durable run keeps of the call before it is worked; ``None`` in any other run.
    step: StepStart | None = None
    rejected_because: str | None = Field(default=None, exclude=True)

    @model_validator(mode="wrap")
    @classmethod
    def _keep_the_id(cls, data: Any, handler: ValidatorFunctionWrapHandler) -> Any:
        try:
            return handler(data)
        except ValidationError as exc:
            if not isinstance(data, dict) or "id" not in data:
                raise
            return cls.model_construct(
                id=str(data["id"]), name="", args={}, rejected_because=str(exc)
            )


class TimerRequestPayload(_RuntimePayload):
    """A durable run's ``setTimeout`` that ran out, to be kept before the script hears of it."""

    id: str
    step: StepStart


class WaitRequestPayload(_RuntimePayload):
    """An ``ask()`` or ``waitFor()`` a durable run's script is blocked on, for days if need be."""

    id: str
    step: StepStart
    request: WaitRequest


class ParkablePayload(_RuntimePayload):
    """Whether everything the script is blocked on is a wait."""

    parkable: bool


class WorkflowHaltedPayload(_RuntimePayload):
    """Why a durable run cannot go on from what was saved."""

    step: str = ""
    reason: str


class WorkflowCompletedPayload(_RuntimePayload):
    status: Literal["completed", "cancelled"] = "completed"
    duration_ms: int = 0
    result: Any = None


class WorkflowFailedPayload(_RuntimePayload):
    error: str = ""
    stack: str = ""
    #: The step of a durable run whose failure ended it; empty for an error of the script's own.
    step: str = ""
    duration_ms: int = 0


# ── Stdout events ──────────────────────────────────────────────────


class WorkflowRuntimeEventBase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ts: int
    run_id: str
    seq: int = Field(ge=0)


class _TypedPayloadEvent(WorkflowRuntimeEventBase, Generic[PayloadT]):
    payload: PayloadT

    def payload_dump(self) -> dict[str, Any]:
        """The payload as the runtime sent it: set fields and unknown keys only."""
        return self.payload.model_dump(exclude_unset=True)


class WorkflowMetaEvent(_TypedPayloadEvent[WorkflowMetaPayload]):
    type: Literal["workflow_meta"] = "workflow_meta"


class AgentRequestEvent(_TypedPayloadEvent[AgentRequestPayload]):
    type: Literal["agent_request"] = "agent_request"


class ToolRequestEvent(_TypedPayloadEvent[ToolRequestPayload]):
    type: Literal["tool_request"] = "tool_request"


class TimerRequestEvent(_TypedPayloadEvent[TimerRequestPayload]):
    type: Literal["timer_request"] = "timer_request"


class WaitRequestEvent(_TypedPayloadEvent[WaitRequestPayload]):
    type: Literal["wait_request"] = "wait_request"


class ParkableEvent(_TypedPayloadEvent[ParkablePayload]):
    type: Literal["parkable"] = "parkable"


class WorkflowHaltedEvent(_TypedPayloadEvent[WorkflowHaltedPayload]):
    type: Literal["workflow_halted"] = "workflow_halted"


class WorkflowCompletedEvent(_TypedPayloadEvent[WorkflowCompletedPayload]):
    type: Literal["workflow_completed"] = "workflow_completed"
    payload: WorkflowCompletedPayload = Field(default_factory=WorkflowCompletedPayload)

    @property
    def phase(self) -> WorkflowRunPhase:
        if self.payload.status == "cancelled":
            return WorkflowRunPhase.CANCELLED
        return WorkflowRunPhase.COMPLETED


class WorkflowFailedEvent(_TypedPayloadEvent[WorkflowFailedPayload]):
    type: Literal["workflow_failed"] = "workflow_failed"
    payload: WorkflowFailedPayload = Field(default_factory=WorkflowFailedPayload)

    @property
    def phase(self) -> WorkflowRunPhase:
        return WorkflowRunPhase.FAILED


class WorkflowProgressEvent(WorkflowRuntimeEventBase):
    """Every type the backend only forwards (``phase_*``, ``agent_*``,
    ``parallel_*``, ``pipeline_*``, ``log``).

    The payload stays a dict on purpose: the backend never reads it, and
    typing each one means mirroring ``workflow_runtime.mjs`` field by field.
    """

    type: str
    payload: dict[str, Any] = Field(default_factory=dict)

    def payload_dump(self) -> dict[str, Any]:
        return dict(self.payload)


_TAGS = {
    "workflow_meta": "meta",
    "agent_request": "agent_request",
    "tool_request": "tool_request",
    "timer_request": "timer_request",
    "wait_request": "wait_request",
    "parkable": "parkable",
    "workflow_halted": "halted",
    "workflow_completed": "completed",
    "workflow_failed": "failed",
}


def _event_tag(value: Any) -> str | None:
    """The union member for one raw event: known types by name, the rest progress."""
    kind = value.get("type") if isinstance(value, dict) else getattr(value, "type", None)
    if not isinstance(kind, str):
        return None
    return _TAGS.get(kind, "progress")


WorkflowRuntimeEvent = Annotated[
    Annotated[WorkflowMetaEvent, Tag("meta")]
    | Annotated[AgentRequestEvent, Tag("agent_request")]
    | Annotated[ToolRequestEvent, Tag("tool_request")]
    | Annotated[TimerRequestEvent, Tag("timer_request")]
    | Annotated[WaitRequestEvent, Tag("wait_request")]
    | Annotated[ParkableEvent, Tag("parkable")]
    | Annotated[WorkflowHaltedEvent, Tag("halted")]
    | Annotated[WorkflowCompletedEvent, Tag("completed")]
    | Annotated[WorkflowFailedEvent, Tag("failed")]
    | Annotated[WorkflowProgressEvent, Tag("progress")],
    Discriminator(_event_tag),
]


class WorkflowRuntimeEventReader:
    """Parses the runtime's stdout lines into :data:`WorkflowRuntimeEvent`."""

    _adapter: ClassVar[TypeAdapter[WorkflowRuntimeEvent]] = TypeAdapter(WorkflowRuntimeEvent)

    @classmethod
    def parse(cls, raw: str) -> WorkflowRuntimeEvent:
        """One line; raises :class:`ValidationError` when it is not an event."""
        return cls._adapter.validate_json(raw)

    @classmethod
    def parse_line(cls, raw: str) -> WorkflowRuntimeEvent | None:
        """One line, or ``None`` for a blank or malformed one."""
        raw = raw.strip()
        if not raw:
            return None
        try:
            return cls.parse(raw)
        except ValidationError:
            return None

    @staticmethod
    def failed_type(exc: ValidationError) -> str | None:
        """The union member a validation error came from, when it got that far."""
        errors = exc.errors()
        loc = errors[0]["loc"] if errors else ()
        return str(loc[0]) if loc else None


# ── Stdin ──────────────────────────────────────────────────────────


class WorkflowCancelCommand(BaseModel):
    """Tells the runtime to reject its in-flight ``agent()`` calls and stop."""

    type: Literal["cancel"] = "cancel"


class AgentResponseMessage(BaseModel):
    """The reply to one :class:`AgentRequestEvent`.

    ``result`` is ``Any`` because the script receives whatever JSON the
    agent produced: text for a plain prompt, an object for a schema call.
    """

    type: Literal["agent_response"] = "agent_response"
    id: str
    ok: bool
    result: Any = None
    error: str | None = None
    #: Whether trying the call again could answer it: a timeout or a failure, not a refusal.
    retryable: bool = False
    #: Whether the call ran past its ``timeoutSeconds``; the script's runtime keeps no clock of its own.
    timed_out: bool = False

    @classmethod
    def success(cls, request_id: str, result: Any) -> AgentResponseMessage:
        return cls(id=request_id, ok=True, result=result)

    @classmethod
    def refusal(cls, request_id: str, error: str) -> AgentResponseMessage:
        return cls(id=request_id, ok=False, error=error)

    @classmethod
    def failure(cls, request_id: str, error: str) -> AgentResponseMessage:
        """A call that failed or timed out, which a call made with ``retries`` tries again."""
        return cls(id=request_id, ok=False, error=error, retryable=True)

    @classmethod
    def timeout(cls, request_id: str, seconds: float) -> AgentResponseMessage:
        """A call that worked for longer than the ``seconds`` it was given."""
        return cls(
            id=request_id,
            ok=False,
            error=f"agent call timed out after {seconds}s",
            retryable=True,
            timed_out=True,
        )


class StepOutcomeMessage(AgentResponseMessage):
    """The reply to a step of a durable run, once it is kept."""

    #: Its place in the order the run's outcomes reach the script.
    order: int
    #: When it was kept, in Unix epoch milliseconds: the script's clock from then on.
    at: int


class ReplayedStep(BaseModel):
    """A step an earlier process kept; ``outcome`` is ``None`` when it is to be worked again."""

    name: str
    kind: str
    fingerprint: str
    attempt: int
    started_at: int
    #: Whether it is a wait that is still open.
    waiting: bool = False
    outcome: StepOutcomeMessage | None = None

    @classmethod
    def of(cls, step: StepRecord) -> ReplayedStep:
        outcome = None
        if step.state.has_outcome:
            error = step.error
            outcome = StepOutcomeMessage(
                id=step.call_id,
                ok=error is None,
                result=step.result,
                error=error.message if error is not None else None,
                retryable=error is not None and error.retryable,
                timed_out=error is not None and error.timed_out,
                order=step.order,
                at=step.finished_at or step.started_at,
            )
        return cls(
            name=step.name,
            kind=step.kind,
            fingerprint=step.fingerprint,
            attempt=step.attempt,
            started_at=step.started_at,
            waiting=step.is_waiting,
            outcome=outcome,
        )


class WorkflowReplayMessage(BaseModel):
    """What a durable run is started or continued from: its script, its input and its steps."""

    type: Literal["replay"] = "replay"
    script: str
    args: dict[str, Any]
    started_at: int
    steps: list[ReplayedStep]

    @classmethod
    def of(cls, run: DurableRun, steps: list[StepRecord]) -> WorkflowReplayMessage:
        return cls(
            script=run.script,
            args=dict(run.args),
            started_at=run.started_at,
            steps=[ReplayedStep.of(step) for step in steps],
        )


# ── Session log and push ───────────────────────────────────────────


class SyntheticTerminalPayload(BaseModel):
    """What a run that exited without a terminal event ends with."""

    status: Literal["completed", "failed", "cancelled"]
    exit_code: int | None
    synthetic: Literal[True] = True


class InterruptedCallPayload(BaseModel):
    """How a call ends that igni stopped during; what a window showed as running."""

    id: str
    label: str
    status: Literal["failed"] = "failed"
    duration_ms: int = 0
    error: str = "igni stopped during this call"


class WorkflowUncertainStep(BaseModel):
    """A step igni stopped during: it may or may not have happened."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(description="The step's name within the run; decide about it by this.")
    kind: str = Field(description="What the step is: `agent` or `tool`.")
    label: str = Field(default="", description="The workflow's own name for the call.")
    started_at: int = Field(description="When its work began, in Unix epoch milliseconds.")

    @classmethod
    def of(cls, step: StepRecord) -> WorkflowUncertainStep:
        return cls(name=step.name, kind=step.kind, label=step.label, started_at=step.started_at)


class WorkflowAttentionPayload(BaseModel):
    """Why a durable run stopped until a person decides."""

    reason: str
    steps: list[WorkflowUncertainStep] = Field(default_factory=list)


class WorkflowOpenWait(BaseModel):
    """What a durable run waits for, as its events and its report tell it."""

    model_config = ConfigDict(extra="ignore")

    key: str = Field(description="The wait's name within the run; answer a question by it.")
    kind: Literal["ask", "wait"] = Field(
        description="`ask` for a question to a person, `wait` for a time."
    )
    title: str = Field(default="", description="The question; empty for a time.")
    options: list[str] = Field(default_factory=list, description="The answers a question takes.")
    opened_at: int = Field(description="When it began, in Unix epoch milliseconds.")
    until: int | None = Field(
        default=None, description="The time waited for, in Unix epoch milliseconds; else null."
    )
    expires_at: int | None = Field(
        default=None,
        description="When it ends unanswered, in Unix epoch milliseconds; null for never.",
    )

    @classmethod
    def of(cls, wait: WaitRecord) -> WorkflowOpenWait:
        return cls(
            key=wait.name,
            kind=wait.request.kind,
            title=wait.request.title,
            options=wait.request.options,
            opened_at=wait.opened_at,
            until=wait.request.until,
            expires_at=wait.expires_at,
        )


class WorkflowWaitOpenedPayload(WorkflowOpenWait):
    """A durable run began to wait."""

    id: str
    #: The question's text, cut: ``list_workflow_waits`` has all of it.
    body: str = ""
    body_truncated: bool = False
    event_key: str

    PREVIEW_CHARS: ClassVar[int] = 240

    @classmethod
    def opened(cls, call_id: str, wait: WaitRecord) -> WorkflowWaitOpenedPayload:
        body = wait.request.body
        return cls(
            **WorkflowOpenWait.of(wait).model_dump(),
            id=call_id,
            body=body[: cls.PREVIEW_CHARS],
            body_truncated=len(body) > cls.PREVIEW_CHARS,
            event_key=f"workflow_wait_opened:{call_id}",
        )


class WorkflowWaitingPayload(BaseModel):
    """A durable run was put away until something it waits for comes."""

    #: The keys of its open waits.
    waits: list[str]


class WorkflowResumedPayload(BaseModel):
    """A durable run goes on from its last finished step."""

    #: How many times it was continued.
    continuation: int


class WorkflowEventRecord(BaseModel):
    """One progress event from a running workflow, as pushed on the
    ``workflow_event`` channel and kept in the session log."""

    # ``payload`` is the runtime's payload, forwarded as-is, or a dumped
    # SyntheticTerminalPayload.
    model_config = ConfigDict(extra="forbid")

    workflow_run_id: str = Field(description="Id of the workflow run the event belongs to.")
    name: str = Field(description="Name of the workflow.")
    ts: int = Field(description="When the event happened, in Unix epoch milliseconds.")
    seq: int = Field(
        description=(
            "Order of the event within its run, from `0`. `-1` for the final event igni "
            "adds itself when the workflow process exits without reporting an end."
        )
    )
    run_seq: int = Field(
        default=0,
        ge=0,
        description=(
            "Position of the event in its run as igni recorded it: `1` for the first, one "
            "more for each event after, with no gaps and no repeats, the final event igni "
            "adds itself included. Pass the last one seen as `since` to "
            "`list_workflow_events` to read what came after it. `0` only in a record kept "
            "by an igni from before it numbered them; a read numbers those in order."
        ),
    )
    type: str = Field(
        description=(
            "Event kind, e.g. `workflow_meta`, `phase_*`, `agent_*`, `parallel_*`, "
            "`pipeline_*`, `log`, and the final `workflow_completed` or `workflow_failed`. A "
            "durable run may go on after its last event: `workflow_needs_attention` (it "
            "stopped until a person decides), `workflow_waiting` (it was put away until "
            "something it waits for comes) and `workflow_failed` can be followed by "
            "`workflow_resumed`. `workflow_wait_opened` and `workflow_wait_resolved` tell of "
            "each question or time it waits for."
        )
    )
    payload: dict[str, WireJson] = Field(
        description=(
            "Event details; keys depend on `type`. `agent_started` carries `prompt_preview`, "
            "the call's prompt cut at 240 characters. `agent_completed` carries `status` "
            "(`completed`, `failed` or `timeout`) and `duration_ms`; a completed call adds "
            "`result` (its answer as text, JSON for a non-string answer, cut at 240 "
            "characters), `result_length` (the whole text's length) and `result_truncated`; "
            "a failed or timed-out call adds `error`. For the final event added by igni: "
            "`status` (`completed`, `failed` or `cancelled`), `exit_code` and `synthetic`. "
            "A durable run's events carry `event_key`, the same for the same event of a "
            "continued run. `workflow_needs_attention` carries `reason` and `steps` (each "
            "with `name`, `kind`, `label` and `started_at`): the steps igni stopped during, "
            "which may or may not have happened. `workflow_wait_opened` carries `key`, `kind` "
            "(`ask` or `wait`), `title`, `body` (cut at 240 characters; `body_truncated`), "
            "`options`, `opened_at`, `until` and `expires_at`; `workflow_wait_resolved` "
            "carries `key`, `kind` and `status` (`answered`, `matched`, `expired` or "
            "`cancelled`), and an answer's `option`, `comment`, `by`, `at` and `via`; "
            "`workflow_waiting` carries `waits`, the keys of those open."
        )
    )

    @classmethod
    def from_event(
        cls, identity: WorkflowRunIdentity, event: WorkflowRuntimeEvent
    ) -> WorkflowEventRecord:
        return cls(
            workflow_run_id=identity.workflow_run_id,
            name=identity.name,
            ts=event.ts,
            seq=event.seq,
            type=event.type,
            payload=event.payload_dump(),
        )

    @property
    def event_key(self) -> str:
        """What names the event across a durable run's continuations; empty for one that has none."""
        key = self.payload.get("event_key")
        return key if isinstance(key, str) else ""

    @classmethod
    def added(
        cls, identity: WorkflowRunIdentity, type_: str, payload: BaseModel
    ) -> WorkflowEventRecord:
        """An event igni adds to a run itself."""
        return cls(
            workflow_run_id=identity.workflow_run_id,
            name=identity.name,
            ts=int(time.time() * 1000),
            seq=-1,
            type=type_,
            payload=payload.model_dump(mode="json"),
        )

    @classmethod
    def synthetic(
        cls, identity: WorkflowRunIdentity, phase: WorkflowRunPhase, exit_code: int | None
    ) -> WorkflowEventRecord:
        status = phase.terminal_status
        return cls(
            workflow_run_id=identity.workflow_run_id,
            name=identity.name,
            ts=int(time.time() * 1000),
            seq=-1,
            type="workflow_failed" if status == "failed" else "workflow_completed",
            payload=SyntheticTerminalPayload(status=status, exit_code=exit_code).model_dump(),
        )
