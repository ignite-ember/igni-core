"""Answers a workflow script's ``agent()`` calls with the session's team or a named agent."""

from __future__ import annotations

import copy
import logging
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

from pydantic_core import PydanticSerializationError

from igni_core.backend.schemas_workflow_events import (
    AgentRequestEvent,
    AgentRequestPayload,
    AgentResponseMessage,
)
from igni_core.backend.workflow_provider_failure import ProviderFailure
from igni_core.backend.workflow_specialist import WorkflowSpecialist
from igni_core.backend.workflow_structured_output import StructuredOutput
from igni_core.core.config.group_policy.gate import RunGate
from igni_core.core.sandbox_approvals.in_effect import ApprovalsInEffect
from igni_core.core.session.message_outcome import OutcomeKind, TurnOutcome
from igni_core.core.session.message_pause_policy import PausePolicyResolver
from igni_core.core.session.persistence.run_history import RunHistory
from igni_core.core.shell_secrets.scope import SecretScope
from igni_core.core.tools.orchestrate_spawn_types import AgentBuildResult
from igni_core.core.tools.spawn_context import SpawnDeadline
from igni_core.core.workflows.records import StepCall

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from igni_core.backend.workflow_hitl import WorkflowApprovalRelay
    from igni_core.core.sandbox_approvals.schemas import RunApprovals
    from igni_core.core.session.core import Session

logger = logging.getLogger(__name__)


class WorkflowAgentBridge:
    """Runs one ``agent_request`` on the agent it names, or ``session.main_team``, and builds the reply.

    Every request gets a reply, ``ok=false`` when it could not be answered:
    the script is blocked on it.
    """

    def __init__(
        self,
        session: Session,
        gate: RunGate,
        relay: WorkflowApprovalRelay | None = None,
        *,
        approvals: RunApprovals | None = None,
        before_step: Callable[[], Awaitable[None]] | None = None,
        secrets: list[str] | None = None,
    ) -> None:
        self._session = session
        # The only secrets the run's shell commands get; ``None`` for all.
        self._secrets = secrets
        # Brings the group up to date before each agent call; ``None`` for a
        # bridge built without a session that can.
        self._before_step = before_step
        # The run's own approvals policy: its calls are decided in it, not the session's mode.
        self._approvals = approvals
        # The run gate of the backend process: no agent call answers
        # while it is closed.
        self._gate = gate
        # The workflow's window onto the session's questions. Without
        # one, an approval the workflow's agent call needs has nobody
        # to answer it, and the call is refused (campaign R664).
        self._relay = relay

    #: How many times one agent call may stop for an approval before the
    #: bridge gives up on it, as the headless pause policy does.
    MAX_RESUMES = PausePolicyResolver.MAX_POLICY_RESUMES

    async def answer(self, request: AgentRequestEvent) -> AgentResponseMessage:
        payload = request.payload
        if payload.rejected_because:
            return AgentResponseMessage.refusal(
                payload.id, f"agent request invalid: {payload.rejected_because}"
            )
        refusal = self._gate.reason
        if refusal:
            return AgentResponseMessage.refusal(payload.id, refusal)
        # Each agent() call is a step of its own: the group as it is now
        # decides this one, and the run in flight moves with it.
        if self._before_step is not None:
            await self._before_step()
        team = self._session.main_team
        if team is None:
            return AgentResponseMessage.refusal(payload.id, "session.main_team not available")
        structured = None
        if payload.output_schema is not None:
            structured = StructuredOutput(payload.output_schema)
            if error := structured.schema_error():
                return AgentResponseMessage.refusal(payload.id, error)
        target = self._target(team, payload)
        if target.error is not None:
            return AgentResponseMessage.refusal(payload.id, target.error)
        runnable = target.agent
        if structured is not None:
            response_format = structured.response_format(runnable.model)
            if response_format is None:
                self._finalize(target)
                return AgentResponseMessage.refusal(
                    payload.id, structured.unsupported(runnable.model)
                )
            if error := structured.provider_error(runnable.model):
                self._finalize(target)
                return AgentResponseMessage.refusal(payload.id, error)
            # A copy of its own, or the team's other calls would answer in this format.
            runnable = runnable if payload.agent else copy.copy(runnable)
            runnable.output_schema = response_format
        prompt = target.task if payload.agent else payload.prompt
        deadline: SpawnDeadline | None = None
        try:
            with ApprovalsInEffect.for_run(self._approvals), SecretScope.for_run(self._secrets):
                # The call's own work is limited, not the time a person takes to answer it.
                async with self._relaying(), SpawnDeadline.running(payload.timeout) as deadline:
                    response, stopped = await self._run(runnable, prompt, request)
        except Exception as exc:  # any agent failure is an ok=false reply: that is the protocol
            if deadline is not None and deadline.expired:
                return AgentResponseMessage.timeout(payload.id, payload.timeout_seconds)
            logger.exception("agent bridge failed for %s", request.run_id)
            return AgentResponseMessage.failure(payload.id, f"agent call failed: {exc}")
        finally:
            footer = self._finalize(target)
        if stopped:
            return AgentResponseMessage.refusal(payload.id, stopped)
        if self._failed(response):
            failure = ProviderFailure.of(TurnOutcome.from_run(response).content)
            return AgentResponseMessage.failure(
                payload.id, failure.refusal(with_schema=structured is not None)
            )
        content = self._content_of(response)
        if structured is not None:
            answer = structured.checked(content)
            if answer.error:
                return AgentResponseMessage.refusal(payload.id, answer.error)
            content = answer.value
        elif footer and isinstance(content, str):
            content = f"{content}{footer}"
        return self._serialisable(AgentResponseMessage.success(payload.id, content))

    def _target(self, team: Any, payload: AgentRequestPayload) -> AgentBuildResult:
        """What answers the call: the agent it names, or the main team."""
        if payload.agent is None:
            return AgentBuildResult(agent=team)
        if not isinstance(payload.prompt, str):
            return AgentBuildResult(error="a call that names an agent takes its prompt as text")
        return WorkflowSpecialist(self._session).build(payload.agent, payload.prompt)

    @staticmethod
    def _finalize(target: AgentBuildResult) -> str:
        """Clean up the agent's worktree, if it ran in one; where its changes landed."""
        return target.sandbox.finalize() if target.sandbox is not None else ""

    @asynccontextmanager
    async def _relaying(self) -> AsyncIterator[None]:
        """The relay open for the length of the call, when there is one.

        Without it the approval channel has nobody to ask, and the
        call stops with ``ok=false`` — which is what a workflow's agent
        call used to do, every time (campaign R664).
        """
        if self._relay is None:
            yield
            return
        await self._relay.open()
        try:
            yield
        finally:
            await self._relay.close()

    def session_id_for(self, request: AgentRequestEvent) -> str:
        """The session a workflow run's agent call is kept in.

        Not the chat's: run under the chat's own id, every call's prompt
        and answer were saved into the chat's history, where the person
        never wrote them and the model read them back on the next turn
        (campaign R664). One per workflow run, shared by its calls; a
        call with a fresh context gets one of its own.
        """
        shared = f"{self._session.session_id}:workflow:{request.run_id}"
        if request.payload.fresh_context:
            return f"{shared}:{request.payload.id}"
        return shared

    async def _run(self, team: Any, prompt: Any, request: AgentRequestEvent) -> tuple[Any, str]:
        """The agent's answer, with every pause on the way answered.

        Returns ``(response, "")``, or ``(None, why)`` when a pause could
        not be answered. A call stopped for an approval was handed to the
        script as its answer — the pause text, as if the agent had
        replied with it (campaign R664). The policy settles what it has
        decided, as for a headless turn; the person is asked about the
        rest, as for a sub-agent's call; and a call they decline, or
        nobody can answer, stops the agent call with ``ok=false`` instead
        of resuming the run with words of igni's own.
        """
        session_id = self.session_id_for(request)
        run = await team.arun(
            prompt, stream=False, session_id=session_id, **await self._run_id(team, request)
        )
        for _ in range(self.MAX_RESUMES):
            if not self._paused(run):
                return run, ""
            policy = PausePolicyResolver(
                evaluator_ref=lambda: self._session.permission_evaluator,
                session_id_ref=lambda: session_id,
                audit=self._session.tool_audit,
            )
            run = await policy.settle(team, run)
            if not self._paused(run):
                return run, ""
            for requirement in TurnOutcome.from_run(run).requirements:
                stopped = await self._ask_person(requirement, request)
                if stopped:
                    return None, stopped
                requirement.confirm()
            run = await team.acontinue_run(
                run_response=run,
                requirements=list(run.requirements or []),
                session_id=session_id,
                stream=False,
            )
        return None, f"agent call stopped for approval more than {self.MAX_RESUMES} times"

    @staticmethod
    async def _run_id(team: Any, request: AgentRequestEvent) -> dict[str, str]:
        """The run id of a durable run's call, from its step, so a later try can find this one.

        A step worked again must not read what an earlier try left in the
        conversation the run's calls share: that turn may have finished, or
        stopped halfway, and the script never heard of it.
        """
        step = request.payload.step
        if step is None:
            return {}
        earlier = StepCall(name=step.name, call_id=request.payload.id).earlier()
        if earlier:
            await RunHistory(team.db).forget([f"{request.run_id}:{call}" for call in earlier])
        return {"run_id": f"{request.run_id}:{request.payload.id}"}

    @staticmethod
    def _failed(run: Any) -> bool:
        """Whether the run came back as an error, which a non-streamed run does instead of raising."""
        return hasattr(run, "status") and TurnOutcome.from_run(run).kind is OutcomeKind.FAILED

    @staticmethod
    def _paused(run: Any) -> bool:
        return hasattr(run, "status") and TurnOutcome.from_run(run).kind is OutcomeKind.PAUSED

    async def _ask_person(self, requirement: Any, request: AgentRequestEvent) -> str:
        """Put one paused call to the person; why the agent call stops, or ``""``."""
        execution = requirement.tool_execution
        tool = str(getattr(execution, "tool_name", "") or "a tool")
        args = dict(getattr(execution, "tool_args", None) or {})
        caller = request.payload.agent or request.payload.label or "workflow"
        answer = await self._session.approval.ask(
            tool, args, f"The workflow's agent call wants to run {tool}.", [caller]
        )
        if answer is None:
            return f"agent call stopped to ask for approval of {tool}, and nobody can answer"
        if not answer:
            return f"agent call stopped: {tool} was declined"
        return ""

    @staticmethod
    def _serialisable(reply: AgentResponseMessage) -> AgentResponseMessage:
        """``reply``, or a refusal when its result cannot go out as JSON."""
        try:
            reply.model_dump_json()
        except PydanticSerializationError as exc:
            return AgentResponseMessage.refusal(
                reply.id, f"agent result is not JSON-serialisable: {exc}"
            )
        return reply

    @staticmethod
    def _content_of(response: Any) -> Any:
        """The agent's content out of a ``TeamRunOutput``.

        The response shape varies by Agno version, so the common fields are
        tried in turn. Returns the raw content (a string for a plain prompt,
        parsed JSON for a schema call) for the script to use directly.
        """
        if response is None:
            return None
        if isinstance(response, (str, dict, list, int, float, bool)):
            return response
        for attr in ("content", "output", "text", "response"):
            value = getattr(response, attr, None)
            if value is not None:
                return value
        messages = getattr(response, "messages", None)
        if messages:
            last = messages[-1]
            if hasattr(last, "content"):
                return last.content
        return str(response)
