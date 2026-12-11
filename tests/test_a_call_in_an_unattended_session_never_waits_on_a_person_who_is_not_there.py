"""Nothing in an unattended session waits on a person who is not there (owner, 2026-12-11).

An app's VM in Auto (``sandbox``) with no client connected waited the
policy's ``guard_wait_seconds`` (300 s) on every call the Bypass guard
stopped, though nobody could answer: a relay existed, so the question was
put. Auto that did not come from the VM's policy — a person's ``/bypass``,
a scheduled task set to Auto — waited for ever, and so did a sub-agent's
pause.

Now an unattended session (an Auto or Strict mode, or an unattended
policy) with no client connected refuses such a call at once, with the
result the model already knows ("Not run: … nobody was available …"). A
client that is connected is asked as before, for as long as the policy's
``guard_wait_seconds`` says, and only while it stays connected. Ask still
waits for its person.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from agno.models.response import ToolExecution
from agno.run import agent as agent_ev
from agno.run import team as team_ev
from agno.run.requirement import RunRequirement

from igni_core.backend.server import BackendServer
from igni_core.core.config.permission_eval import PermissionEvaluator, PermissionMode
from igni_core.core.config.schemas.safety import BypassGuardConfig
from igni_core.core.hooks.bypass_fallback import RulesOnlyFallback
from igni_core.core.hooks.bypass_guard import BypassGuard
from igni_core.core.hooks.bypass_judge import HarmScore
from igni_core.core.mcp.hints import ToolHintsRegistry
from igni_core.core.sandbox_approvals.enums import ApprovalsMode
from igni_core.core.sandbox_approvals.in_effect import ApprovalsInEffect
from igni_core.core.sandbox_approvals.schemas import ApprovalsPolicy
from igni_core.core.session.tool_approval import ToolCallApprovalChannel
from igni_core.core.sub_agent_hitl import SubAgentHITLCoordinator
from igni_core.core.tools.orchestrate_agent_stream import SubAgentStreamHandler
from igni_core.core.tools.orchestrate_events import RunErrorEvent
from igni_core.core.tools.orchestrate_registry import SubAgentRegistry
from igni_core.core.tools.orchestrate_stream_context import StreamContext, StreamSinks
from igni_core.core.tools.orchestrate_symbols import NO_BRIDGE
from igni_core.core.tools.orchestrate_team_stream import TeamStreamHandler
from igni_core.protocol import messages as msg

#: Well past every wait a test expects to be cut short, and well under a policy's.
LONG = 0.6


@pytest.fixture(autouse=True)
def _no_stray_policy(monkeypatch: pytest.MonkeyPatch):
    """No VM policy left by another test; a client leaving is noticed quickly."""
    monkeypatch.setattr(SubAgentHITLCoordinator, "ATTENDANCE_POLL_SECONDS", 0.05)
    ApprovalsInEffect.publish(None, None)
    yield
    ApprovalsInEffect.publish(None, None)


def _the_vm_is_in_sandbox(guard_wait_seconds: float | None = 300.0) -> None:
    ApprovalsInEffect.publish(
        ApprovalsPolicy(
            mode=ApprovalsMode.SANDBOX, set_on="app x", guard_wait_seconds=guard_wait_seconds
        ),
        None,
    )


class _Clients:
    """How many clients are connected now."""

    def __init__(self, count: int) -> None:
        self.count = count

    def attached(self) -> bool:
        return self.count > 0


def _coordinator(mode: PermissionMode, clients: _Clients) -> SubAgentHITLCoordinator:
    coordinator = SubAgentHITLCoordinator()
    evaluator = PermissionEvaluator.from_strings(mode=mode.value)
    coordinator.use_policy(lambda: evaluator)
    coordinator.attend_by(clients.attached)
    # The backend's relay runs whether or not anybody is connected.
    coordinator.open_relay()
    return coordinator


class _Harmful:
    model = "typed-decisions"

    async def score(self, _text: str) -> HarmScore:
        return HarmScore(probability=0.99, question="destructive")


def _guard(tmp_path: Path, coordinator: SubAgentHITLCoordinator) -> BypassGuard:
    return BypassGuard(
        config=BypassGuardConfig(explain=False),
        project_dir=tmp_path,
        in_bypass=lambda: True,
        ask=ToolCallApprovalChannel(coordinator).ask,
        tool_hints=ToolHintsRegistry(),
        judge=_Harmful(),  # type: ignore[arg-type]
        fallback=RulesOnlyFallback(),
    )


async def _stopped(tmp_path: Path, coordinator: SubAgentHITLCoordinator) -> str | None:
    return await asyncio.wait_for(
        _guard(tmp_path, coordinator).check(
            "run_shell_command", {"command": "rm -rf ~"}, ["editor"]
        ),
        timeout=5,
    )


def _nobody_was_available(refusal: str | None) -> bool:
    return (
        refusal is not None
        and refusal.startswith("Not run: this call needed the user's approval because it ")
        and refusal.endswith(", and nobody was available to give it.")
    )


async def test_a_guard_stop_in_an_unattended_sandbox_vm_is_not_run_at_once(tmp_path: Path) -> None:
    _the_vm_is_in_sandbox()
    coordinator = _coordinator(PermissionMode.BYPASS_PERMISSIONS, _Clients(0))

    started = time.perf_counter()
    refusal = await _stopped(tmp_path, coordinator)

    assert time.perf_counter() - started < 0.5
    assert _nobody_was_available(refusal), refusal
    assert not coordinator.new_arrival.is_set(), "nothing was put to a window nobody has open"
    assert coordinator.pending.ids() == []


async def test_a_guard_stop_in_a_persons_auto_with_nobody_connected_is_not_run_at_once(
    tmp_path: Path,
) -> None:
    """A person's ``/bypass``, or a scheduled task set to Auto, on a VM with no policy."""
    coordinator = _coordinator(PermissionMode.BYPASS_PERMISSIONS, _Clients(0))

    started = time.perf_counter()
    refusal = await _stopped(tmp_path, coordinator)

    assert time.perf_counter() - started < 0.5
    assert _nobody_was_available(refusal), refusal


async def test_a_question_under_an_unattended_vm_policy_is_refused_whatever_the_sessions_mode() -> (
    None
):
    """The VM's policy is Auto; the session's own mode is not (a person chose Ask there)."""
    _the_vm_is_in_sandbox()
    coordinator = _coordinator(PermissionMode.DEFAULT, _Clients(0))

    answer = await asyncio.wait_for(
        ToolCallApprovalChannel(coordinator).ask("run_shell_command", {"command": "x"}, "r", []),
        timeout=0.5,
    )

    assert answer is None
    assert not coordinator.new_arrival.is_set()


async def test_a_connected_client_is_asked_and_its_answer_counts(tmp_path: Path) -> None:
    _the_vm_is_in_sandbox()
    coordinator = _coordinator(PermissionMode.BYPASS_PERMISSIONS, _Clients(1))
    check = asyncio.create_task(_stopped(tmp_path, coordinator))

    await asyncio.wait_for(coordinator.new_arrival.wait(), timeout=2)
    (handle,) = coordinator.list_new_pending()
    await coordinator.resolve(handle.requirement_id, msg.HITLAction.CONFIRM)

    assert await check is None, "approved: the call runs"


async def test_the_policys_own_wait_holds_while_a_client_is_connected(tmp_path: Path) -> None:
    _the_vm_is_in_sandbox(guard_wait_seconds=0.3)
    coordinator = _coordinator(PermissionMode.BYPASS_PERMISSIONS, _Clients(1))

    started = time.perf_counter()
    refusal = await _stopped(tmp_path, coordinator)

    assert 0.3 <= time.perf_counter() - started < 2
    assert _nobody_was_available(refusal)


async def test_a_wait_for_ever_ends_when_the_last_client_leaves(tmp_path: Path) -> None:
    _the_vm_is_in_sandbox(guard_wait_seconds=None)
    clients = _Clients(1)
    coordinator = _coordinator(PermissionMode.BYPASS_PERMISSIONS, clients)
    check = asyncio.create_task(_stopped(tmp_path, coordinator))

    await asyncio.wait_for(coordinator.new_arrival.wait(), timeout=2)
    await asyncio.sleep(LONG)
    assert not check.done(), "a connected client is waited for, as the policy says"

    clients.count = 0
    assert _nobody_was_available(await asyncio.wait_for(check, timeout=1))
    assert coordinator.pending.ids() == [], "the question is withdrawn"


async def test_ask_with_nobody_connected_still_waits_for_its_person() -> None:
    coordinator = _coordinator(PermissionMode.DEFAULT, _Clients(0))
    ask = asyncio.create_task(
        ToolCallApprovalChannel(coordinator).ask("run_shell_command", {"command": "x"}, "r", [])
    )

    await asyncio.wait_for(coordinator.new_arrival.wait(), timeout=2)
    await asyncio.sleep(LONG)

    assert not ask.done(), "the person answers when they come back"
    ask.cancel()


# ── a sub-agent's pause ─────────────────────────────────────────────


class _Undecided:
    """An Auto session whose policy could not decide the paused call (it raised)."""

    mode = PermissionMode.BYPASS_PERMISSIONS

    def evaluate_outcome(self, _name: str, _args: dict[str, Any]) -> Any:
        raise RuntimeError("the evaluator failed")


class _Runnable:
    def __init__(self, paused: Any, completed: Any) -> None:
        self._paused, self._completed = paused, completed
        self.continued: list[dict[str, Any]] = []

    def arun(self, task: str, *, stream: bool = True, stream_events: bool = False) -> Any:
        return self._play(self._paused)

    def acontinue_run(self, run_response: Any = None, **kwargs: Any) -> Any:
        self.continued.append(kwargs)
        return self._play(self._completed)

    @staticmethod
    async def _play(event: Any) -> Any:
        yield event

    async def aget_run_output(self, *, run_id: str, session_id: str) -> Any:
        return None

    async def aget_last_run_output(self, *, session_id: str) -> Any:
        return None


def _requirement() -> RunRequirement:
    return RunRequirement(
        tool_execution=ToolExecution(
            tool_name="run_shell_command",
            tool_args={"command": "make deploy"},
            tool_call_id="c-1",
            requires_confirmation=True,
        )
    )


def _context(runnable: _Runnable, coordinator: SubAgentHITLCoordinator, events: list) -> Any:
    return StreamContext(
        runnable=runnable,
        task="t",
        agent_path=["explorer"],
        card_id="",
        sinks=StreamSinks(
            on_progress=events.append,
            event_appender=None,
            hitl_coordinator=coordinator,
            subagent_registry=SubAgentRegistry(),
        ),
    )


def _auto(clients: _Clients) -> SubAgentHITLCoordinator:
    coordinator = SubAgentHITLCoordinator()
    coordinator.use_policy(lambda: _Undecided())  # type: ignore[arg-type, return-value]
    coordinator.attend_by(clients.attached)
    return coordinator


_HANDLERS = pytest.mark.parametrize(
    ("handler_type", "paused", "completed"),
    [
        (SubAgentStreamHandler, agent_ev.RunPausedEvent, agent_ev.RunCompletedEvent),
        (TeamStreamHandler, team_ev.RunPausedEvent, team_ev.RunCompletedEvent),
    ],
    ids=["agent", "team"],
)


def _handler(handler_type: Any, paused: Any, completed: Any, coordinator: Any, events: list):
    runnable = _Runnable(
        paused(run_id="r", session_id="s", requirements=[_requirement()]),
        completed(content="done"),
    )
    return handler_type(_context(runnable, coordinator, events)), runnable


@_HANDLERS
async def test_a_sub_agents_pause_in_auto_with_nobody_connected_ends_its_run_at_once(
    handler_type: Any, paused: Any, completed: Any
) -> None:
    coordinator = _auto(_Clients(0))
    events: list[Any] = []
    handler, runnable = _handler(handler_type, paused, completed, coordinator, events)

    started = time.perf_counter()
    await asyncio.wait_for(handler.run(), timeout=5)

    assert time.perf_counter() - started < 0.5
    assert runnable.continued == [], "nothing ran that nobody approved"
    assert handler.state.unfinished == NO_BRIDGE
    assert not coordinator.new_arrival.is_set()
    if handler_type is SubAgentStreamHandler:
        assert [e.error for e in events if isinstance(e, RunErrorEvent)] == [NO_BRIDGE]


@_HANDLERS
async def test_a_sub_agents_pause_ends_when_the_last_client_leaves(
    handler_type: Any, paused: Any, completed: Any
) -> None:
    clients = _Clients(1)
    coordinator = _auto(clients)
    events: list[Any] = []
    handler, runnable = _handler(handler_type, paused, completed, coordinator, events)
    running = asyncio.create_task(handler.run())

    await asyncio.wait_for(coordinator.new_arrival.wait(), timeout=2)
    await asyncio.sleep(LONG)
    assert not running.done(), "a connected client is waited for"

    clients.count = 0
    await asyncio.wait_for(running, timeout=1)
    assert runnable.continued == []
    assert handler.state.unfinished == NO_BRIDGE
    assert coordinator.waiting_count == 0


def test_a_backend_session_knows_whether_a_client_is_connected_now() -> None:
    coordinator = SubAgentHITLCoordinator()
    evaluator = PermissionEvaluator.from_strings(mode=PermissionMode.BYPASS_PERMISSIONS.value)
    coordinator.use_policy(lambda: evaluator)
    server = BackendServer.__new__(BackendServer)
    server._session = SimpleNamespace(sub_agent_hitl=coordinator, mode=MagicMock())  # type: ignore[assignment]
    server.controllers = SimpleNamespace(runs=MagicMock())  # type: ignore[assignment]
    server._plan_by_mode = MagicMock()  # type: ignore[assignment]
    transport = SimpleNamespace(client_count=0, send=MagicMock())

    server.attach_runtime(SimpleNamespace(transport=transport))  # type: ignore[arg-type]

    assert coordinator.nobody_to_ask is True, "no client: refused, not asked"
    transport.client_count = 1
    assert coordinator.nobody_to_ask is False, "a client: asked"
    assert BackendServer._has_windows(SimpleNamespace()) is True, "cannot say: somebody may be"
