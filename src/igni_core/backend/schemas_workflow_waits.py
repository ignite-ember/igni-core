"""What a client reads about the open questions of a session's workflow runs, and answers.

The RPC contracts of ``LIST_WORKFLOW_WAITS`` and ``ANSWER_WORKFLOW_ASK``, and
:class:`WaitReply`, which tells a script what its wait came to.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from igni_core.backend.schemas_workflow_events import AgentResponseMessage, WorkflowOpenWait
from igni_core.core.workflows.records import DurableRun
from igni_core.core.workflows.waits import MAX_COMMENT_CHARS, WaitRecord, WaitState


class WorkflowWaitListRequest(BaseModel):
    """``LIST_WORKFLOW_WAITS`` params: none (``session_id`` and the like are ignored)."""

    model_config = ConfigDict(extra="ignore")


class WorkflowWait(WorkflowOpenWait):
    """One question or time a workflow run of the session waits for."""

    workflow_run_id: str = Field(description="Id of the run that waits.")
    name: str = Field(description="Name of its workflow.")
    body: str = Field(default="", description="The question's whole text; empty for a time.")

    @classmethod
    def of_run(cls, run: DurableRun, wait: WaitRecord) -> WorkflowWait:
        return cls(
            **WorkflowOpenWait.of(wait).model_dump(),
            workflow_run_id=run.workflow_run_id,
            name=run.name,
            body=wait.request.body,
        )


class WorkflowAnswerRequest(BaseModel):
    """Arguments for answering a workflow's question."""

    model_config = ConfigDict(extra="ignore", coerce_numbers_to_str=True)

    workflow_run_id: str = Field(min_length=1, description="Id of the run that asks.")
    key: str = Field(min_length=1, description="The question's `key`, from `list_workflow_waits`.")
    option: str = Field(description="The answer: one of the question's `options`, as written.")
    comment: str = Field(
        default="",
        max_length=MAX_COMMENT_CHARS,
        description="Anything to add, given to the workflow as it is written.",
    )


class WorkflowAnswerResponse(BaseModel):
    """The answer was taken; the run goes on."""

    model_config = ConfigDict(extra="forbid")

    workflow_run_id: str = Field(description="Id of the run that asked.")
    key: str = Field(description="The question's key.")
    option: str = Field(description="The answer that was taken.")


class AskResult(BaseModel):
    """What ``ask()`` resolves with."""

    status: Literal["answered", "expired"]
    option: str | None = None
    comment: str = ""
    by: str | None = None
    #: In Unix epoch milliseconds.
    at: int | None = None
    via: str | None = None


class WaitResult(BaseModel):
    """What ``waitFor()`` resolves with."""

    status: Literal["matched", "expired"]
    index: int | None = None
    payload: None = None


class WaitReply:
    """The reply to a script's ``ask()`` or ``waitFor()`` once it is settled."""

    @classmethod
    def of(cls, call_id: str, wait: WaitRecord) -> AgentResponseMessage:
        request = wait.request
        if wait.state is WaitState.RESOLVED:
            result = cls._answered(wait) if request.kind == "ask" else cls._matched(wait)
            return AgentResponseMessage.success(call_id, result.model_dump())
        if request.on_expire == "fail":
            why = (
                f"nobody answered '{request.title}' in time"
                if request.kind == "ask"
                else f"what '{wait.name}' waits for did not come in time"
            )
            return AgentResponseMessage(id=call_id, ok=False, error=why, timed_out=True)
        expired = (
            AskResult(status="expired", at=wait.resolved_at)
            if request.kind == "ask"
            else WaitResult(status="expired")
        )
        return AgentResponseMessage.success(call_id, expired.model_dump())

    @staticmethod
    def _answered(wait: WaitRecord) -> AskResult:
        answer = wait.answer
        return AskResult(
            status="answered",
            option=answer.option if answer is not None else None,
            comment=answer.comment if answer is not None else "",
            by=wait.answered_by or None,
            at=wait.resolved_at,
            via=wait.via or None,
        )

    @staticmethod
    def _matched(wait: WaitRecord) -> WaitResult:
        return WaitResult(status="matched", index=wait.request.until_index)


__all__ = [
    "AskResult",
    "WaitReply",
    "WaitResult",
    "WorkflowAnswerRequest",
    "WorkflowAnswerResponse",
    "WorkflowWait",
    "WorkflowWaitListRequest",
]
