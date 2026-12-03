"""A spawned agent's paused call is decided like the main agent's, and a run that
does not finish is a failed spawn.

Session 47f0d603 (cloud, Auto): three ``explorer`` sub-agents paused on a
call that needed confirmation, their runs ended ``cancelled``, and Agno's
stand-in "I have tools to execute, but I need confirmation." went back to
the main agent as each sub-agent's answer, its ``spawn_agent`` audited as
a success. The paused call never ran.

Each test drives a real Agno ``Agent`` (scripted model, real session
store) through the spawn's stream handler.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from agno.agent import Agent
from agno.db.in_memory import InMemoryDb
from agno.models.base import Model
from agno.models.response import ModelResponse
from agno.run.agent import RunContinuedEvent
from agno.tools import tool

from igni_core.core.config.permission_eval import PermissionEvaluator
from igni_core.core.config.schemas.safety import BypassGuardConfig
from igni_core.core.config.settings import Settings
from igni_core.core.decisions import DecisionsUnavailable
from igni_core.core.hooks.bypass_guard import BypassGuard
from igni_core.core.hooks.executor import HookExecutor
from igni_core.core.hooks.subagent_tool_hook import SubAgentToolHook
from igni_core.core.hooks.tool_hook import ToolEventHook
from igni_core.core.mcp.hints import ToolHintsRegistry
from igni_core.core.sub_agent_hitl import SubAgentHITLCoordinator
from igni_core.core.tools.exceptions import SubAgentRunUnfinished
from igni_core.core.tools.orchestrate_agent_stream import SubAgentStreamHandler
from igni_core.core.tools.orchestrate_events import AgentCompletedEvent
from igni_core.core.tools.orchestrate_registry import SubAgentRegistry
from igni_core.core.tools.orchestrate_spawn_runner import SpawnRunner
from igni_core.core.tools.orchestrate_stream_context import StreamContext, StreamSinks
from igni_core.core.tools.orchestrate_streaming import run_agent_streaming
from igni_core.core.utils.audit import AuditLogger
from igni_core.core.utils.tool_audit import ToolAudit

PLACEHOLDER_START = "I have tools to execute"


class _Shell:
    """A confirmation-gated shell tool that records what it ran."""

    def __init__(self) -> None:
        self.ran: list[str] = []

        @tool(name="run_shell_command", requires_confirmation=True)
        def run_shell_command(command: str) -> str:
            """Run a shell command."""
            self.ran.append(command)
            return f"ran {command}"

        self.tool = run_shell_command


class _Model(Model):
    """Calls the shell once, then answers with what the call returned."""

    def __init__(self) -> None:
        super().__init__(id="scripted", provider="test")

    @staticmethod
    def _answer(messages: list[Any]) -> ModelResponse:
        last = messages[-1]
        if last.role == "tool":
            return ModelResponse(role="assistant", content=f"explored: {last.content}")
        return ModelResponse(
            role="assistant",
            tool_calls=[
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {
                        "name": "run_shell_command",
                        "arguments": json.dumps({"command": "ls src"}),
                    },
                }
            ],
        )

    async def ainvoke_stream(self, *args: Any, **kwargs: Any) -> Any:
        yield self._answer(kwargs["messages"])

    async def ainvoke(self, *args: Any, **kwargs: Any) -> ModelResponse:
        return self._answer(kwargs["messages"])

    def invoke(self, *args: Any, **kwargs: Any) -> ModelResponse:  # pragma: no cover
        raise NotImplementedError

    def invoke_stream(self, *args: Any, **kwargs: Any) -> Any:  # pragma: no cover
        raise NotImplementedError

    def _parse_provider_response(self, response: Any, **kwargs: Any) -> ModelResponse:
        return response

    def _parse_provider_response_delta(self, response: Any) -> ModelResponse:
        return response


def _explorer(shell: _Shell, hooks: list[Any] | None = None) -> Agent:
    return Agent(
        name="explorer",
        model=_Model(),
        tools=[shell.tool],
        db=InMemoryDb(),
        tool_hooks=hooks,
    )


def _coordinator(mode: str = "default") -> SubAgentHITLCoordinator:
    coordinator = SubAgentHITLCoordinator()
    evaluator = PermissionEvaluator.from_strings(mode=mode)
    coordinator.use_policy(lambda: evaluator)
    return coordinator


def _context(agent: Agent, coordinator: SubAgentHITLCoordinator, events: list[Any]) -> Any:
    return StreamContext(
        runnable=agent,
        task="explore",
        agent_path=["explorer"],
        card_id="",
        sinks=StreamSinks(
            on_progress=events.append,
            hitl_coordinator=coordinator,
            subagent_registry=SubAgentRegistry(),
        ),
    )


async def _answer_when_asked(
    coordinator: SubAgentHITLCoordinator, action: str, before: Any = None
) -> list[str]:
    """The window: wait for the sub-agent's question, then answer it."""
    while True:
        await coordinator.new_arrival.wait()
        coordinator.new_arrival.clear()
        pending = coordinator.list_new_pending()
        if pending:
            break
    if before is not None:
        before(pending)
    for handle in pending:
        await coordinator.resolve(handle.requirement_id, action)
    return [str(h.entry.requirement.tool_execution.tool_name) for h in pending]


class TestAutoMode:
    @pytest.mark.asyncio
    async def test_the_policy_confirms_and_the_sub_agent_answers_with_the_tools_result(self):
        shell = _Shell()
        coordinator = _coordinator("bypassPermissions")

        response, _ = await asyncio.wait_for(
            run_agent_streaming(_context(_explorer(shell), coordinator, [])), timeout=15
        )

        assert shell.ran == ["ls src"]
        assert response == "explored: ran ls src"
        assert coordinator.waiting_count == 0

    @pytest.mark.asyncio
    async def test_a_safety_model_that_answers_503_leaves_the_call_to_the_rules(self):
        """Laya down: Bypass's last check falls back to its rules, as for the
        main agent, so a harmless call runs instead of pausing or failing."""

        class _Down:
            async def score(self, text: str) -> Any:
                raise DecisionsUnavailable("decision service answered 503")

        guard = BypassGuard(
            config=BypassGuardConfig(),
            project_dir=None,
            in_bypass=lambda: True,
            ask=None,
            tool_hints=ToolHintsRegistry(),
            judge=_Down(),  # type: ignore[arg-type]
        )
        shell = _Shell()
        agent = _explorer(shell, SubAgentToolHook.on(None, None, "s", lambda: guard))

        response, _ = await asyncio.wait_for(
            run_agent_streaming(_context(agent, _coordinator("bypassPermissions"), [])),
            timeout=15,
        )

        assert shell.ran == ["ls src"]
        assert response == "explored: ran ls src"


class TestAskMode:
    @pytest.mark.asyncio
    async def test_the_question_reaches_the_window_and_an_approval_continues_the_run(self):
        shell = _Shell()
        coordinator = _coordinator()
        window = asyncio.create_task(_answer_when_asked(coordinator, "confirm"))

        response, _ = await asyncio.wait_for(
            run_agent_streaming(_context(_explorer(shell), coordinator, [])), timeout=15
        )

        assert await window == ["run_shell_command"]
        assert shell.ran == ["ls src"]
        assert response == "explored: ran ls src"

    @pytest.mark.asyncio
    async def test_a_refusal_never_runs_the_call_and_never_answers_with_the_placeholder(self):
        shell = _Shell()
        coordinator = _coordinator()
        window = asyncio.create_task(_answer_when_asked(coordinator, "reject"))

        response, _ = await asyncio.wait_for(
            run_agent_streaming(_context(_explorer(shell), coordinator, [])), timeout=15
        )

        await window
        assert shell.ran == []
        assert response == "explored: Blocked: the person declined 'run_shell_command'."
        assert PLACEHOLDER_START not in response


class _CancelledAsItContinues(Agent):
    """An explorer whose run is cancelled the moment its continuation starts."""

    def acontinue_run(self, *args: Any, **kwargs: Any) -> Any:  # type: ignore[override]
        stream = super().acontinue_run(*args, **kwargs)

        async def cancelled() -> Any:
            async for event in stream:
                if isinstance(event, RunContinuedEvent):
                    Agent.cancel_run(str(event.run_id))
                yield event

        return cancelled()


def _cancelled_explorer(shell: _Shell) -> Agent:
    return _CancelledAsItContinues(
        name="explorer", model=_Model(), tools=[shell.tool], db=InMemoryDb()
    )


class TestARunThatDoesNotFinish:
    @pytest.mark.asyncio
    async def test_a_run_cancelled_after_its_pause_is_a_failure_not_the_placeholder(self):
        """The session's signature: the stored run ``CANCELLED`` with Agno's
        49-character stand-in as its content, streamed back as the answer."""
        shell = _Shell()
        events: list[Any] = []
        context = _context(_cancelled_explorer(shell), _coordinator("bypassPermissions"), events)

        with pytest.raises(SubAgentRunUnfinished) as raised:
            await asyncio.wait_for(run_agent_streaming(context), 15)

        assert shell.ran == []
        assert "was cancelled" in raised.value.reason
        assert PLACEHOLDER_START not in raised.value.reason
        completed = [e for e in events if isinstance(e, AgentCompletedEvent)]
        assert completed and all(e.is_error for e in completed)

    @pytest.mark.asyncio
    async def test_the_handler_never_hands_back_the_placeholder(self):
        shell = _Shell()
        handler = SubAgentStreamHandler(
            _context(_cancelled_explorer(shell), _coordinator("bypassPermissions"), [])
        )

        response, _ = await asyncio.wait_for(handler.run(), timeout=15)

        assert response == ""
        assert "was cancelled" in handler.state.unfinished

    @pytest.mark.asyncio
    async def test_the_store_saying_cancelled_is_enough(self):
        """Without the cancel event, the stored status still fails the run."""
        shell = _Shell()
        handler = SubAgentStreamHandler(
            _context(_cancelled_explorer(shell), _coordinator("bypassPermissions"), [])
        )
        handler._on_run_cancelled = _ignore  # type: ignore[method-assign]

        response, _ = await asyncio.wait_for(handler.run(), timeout=15)

        assert response == ""
        assert handler.state.unfinished == f"Run {handler.state.current_run_id} was cancelled"

    @pytest.mark.asyncio
    async def test_a_pause_nobody_can_answer_is_a_failure_not_the_placeholder(self):
        shell = _Shell()
        coordinator = _coordinator()
        coordinator.mark_unattended()

        with pytest.raises(SubAgentRunUnfinished) as raised:
            await asyncio.wait_for(
                run_agent_streaming(_context(_explorer(shell), coordinator, [])), 15
            )

        assert shell.ran == []
        assert raised.value.reason == "paused: no HITL bridge available"


async def _ignore(event: Any) -> None:
    return None


class _Spawn(SpawnRunner):
    """A spawn whose stream ends the way ``error`` says."""

    def __init__(self, error: BaseException) -> None:
        self._error = error
        self._spawn_timeout = 30
        self._hooks = _NoHooks()
        self._context = _NoContext()  # type: ignore[assignment]

    async def _execute(self) -> tuple[str, list[str]]:
        raise self._error

    def _agent_label(self) -> str:
        return "explorer"

    def _exception_message(self, exc: Exception) -> str:
        return f"Error running sub-agent 'explorer': {exc}"


class _NoHooks:
    card_id = "c"

    async def fire_start(self, payload: Any) -> None:
        return None

    async def fire_stop_once(self, payload: Any) -> None:
        self.stopped = payload


class _Budget:
    def try_reserve(self, n: int) -> None:
        return None


class _Scope:
    current_depth = 0
    max_depth = 5
    budget = _Budget()


class _Wiring:
    session_id = "sess-42"


class _NoContext:
    scope = _Scope()
    wiring = _Wiring()
    task = "explore"


class TestTheParentAndTheAudit:
    @pytest.mark.asyncio
    async def test_the_parent_gets_the_spawn_error_and_the_audit_says_error(self, tmp_path: Path):
        settings = Settings()
        settings.storage.audit_log = str(tmp_path / "audit.log")
        audit = ToolAudit(AuditLogger(settings), lambda: "sess-42")
        hook = ToolEventHook(
            HookExecutor({}),
            session_id="sess-42",
            permission_evaluator=PermissionEvaluator.from_strings(mode="bypassPermissions"),
            audit=audit,
        )
        spawn = _Spawn(SubAgentRunUnfinished("Run r-1 was cancelled"))

        async def spawn_agent(**_: Any) -> str:
            return await spawn.run()

        result = await hook(name="spawn_agent", func=spawn_agent, args={"agent_name": "explorer"})

        assert "Error running sub-agent 'explorer': Run r-1 was cancelled" in str(result)
        (line,) = (tmp_path / "audit.log").read_text().splitlines()
        entry = json.loads(line)
        assert entry["tool"] == "spawn_agent"
        assert entry["status"] == "error"
        assert entry["details"]["error_type"] == "SubAgentRunUnfinished"

    @pytest.mark.asyncio
    async def test_a_nested_spawns_failure_is_not_charged_to_the_outer_call(self, tmp_path: Path):
        settings = Settings()
        settings.storage.audit_log = str(tmp_path / "audit.log")
        audit = ToolAudit(AuditLogger(settings), lambda: "sess-42")
        hook = ToolEventHook(HookExecutor({}), session_id="sess-42", audit=audit)
        inner = _Spawn(SubAgentRunUnfinished("Run r-2 was cancelled"))

        class _Outer(_Spawn):
            async def _execute(self) -> tuple[str, list[str]]:
                return await inner.run(), []

            def format_result(self, *, elapsed: float, result: str, activity: list[str]) -> str:
                return f"outer saw: {result}"

        async def spawn_agent(**_: Any) -> str:
            return await _Outer(RuntimeError()).run()

        await hook(name="spawn_agent", func=spawn_agent, args={})

        entry = json.loads((tmp_path / "audit.log").read_text().splitlines()[0])
        assert entry["status"] == "success"
