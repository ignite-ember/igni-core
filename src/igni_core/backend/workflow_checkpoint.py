"""What one durable run keeps as it goes: each step before it is worked, its outcome before it is told.

A step's start is written before its work begins, and its outcome before the
script receives it, so whenever igni stops, what is kept says of every step
that it finished, that it may have happened, or that it never began.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any

from igni_core.backend.schemas_workflow_events import AgentResponseMessage, StepOutcomeMessage
from igni_core.core.workflows.records import (
    MAX_RESULT_BYTES,
    DurableRun,
    DurableRunState,
    StepError,
    StepRecord,
    StepStart,
)
from igni_core.core.workflows.store import WorkflowStore
from igni_core.core.workflows.waits import WaitRecord, WaitRequest


class WorkflowCheckpoint:
    """The kept side of one live durable run, for as long as this process has its claim."""

    def __init__(self, store: WorkflowStore, run: DurableRun) -> None:
        self._store = store
        self._run = run
        # Outcomes reach the script in the order they were kept, or a replay
        # would hand them over in another.
        self._in_order = asyncio.Lock()

    @property
    def run(self) -> DurableRun:
        return self._run

    async def begin(self, step: StepStart) -> None:
        await self._store.begin(self._run.workflow_run_id, self._run.claim, step)

    async def open_wait(self, step: StepStart, request: WaitRequest) -> WaitRecord:
        return await self._store.open_wait(
            self._run.workflow_run_id, self._run.claim, step, request
        )

    async def wait(self, name: str) -> WaitRecord | None:
        return await self._store.wait(self._run.workflow_run_id, name)

    async def park(self) -> bool:
        """Let the run go while it only waits; ``False`` when it can go on after all."""
        return await self._store.park(self._run.workflow_run_id, self._run.claim)

    async def finish(
        self,
        step: StepStart,
        reply: AgentResponseMessage,
        send: Callable[[StepOutcomeMessage], Awaitable[bool]],
    ) -> bool:
        """Keep ``reply`` as the step's outcome, then ``send`` it; whether it was sent."""
        reply = self._bounded(reply)
        # As the script reads it, so a replay hands it the same.
        result: Any = json.loads(reply.model_dump_json())["result"]
        error = (
            None
            if reply.ok
            else StepError(
                message=reply.error or "the call failed",
                retryable=reply.retryable,
                timed_out=reply.timed_out,
            )
        )
        async with self._in_order:
            kept = await self._store.finish(
                self._run.workflow_run_id, self._run.claim, step.name, result=result, error=error
            )
            outcome = StepOutcomeMessage(
                **reply.model_dump(exclude={"result"}), result=result, order=kept.order, at=kept.at
            )
            return await send(outcome)

    @staticmethod
    def _bounded(reply: AgentResponseMessage) -> AgentResponseMessage:
        if not reply.ok:
            return reply
        size = len(reply.model_dump_json().encode("utf-8"))
        if size <= MAX_RESULT_BYTES:
            return reply
        return AgentResponseMessage.refusal(
            reply.id,
            f"the result is {size} bytes, and a durable workflow keeps at most {MAX_RESULT_BYTES} "
            "for one step: save it to a file and return its path",
        )

    async def steps(self) -> list[StepRecord]:
        return await self._store.steps(self._run.workflow_run_id)

    async def settle(
        self, state: DurableRunState, *, detail: str = "", failed_step: str = ""
    ) -> None:
        """Say where the run stands now that no process works on it."""
        await self._store.settle(
            self._run.workflow_run_id,
            self._run.claim,
            state,
            detail=detail,
            failed_step=failed_step,
        )

    async def let_go(self) -> None:
        """Leave the run as it is, for whichever igni comes next."""
        await self._store.settle(
            self._run.workflow_run_id, self._run.claim, DurableRunState.RUNNING
        )


__all__ = ["WorkflowCheckpoint"]
