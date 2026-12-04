"""A turn's wall clock stands still while an approval waits on the person.

Approvals have no expiry, and a spawn's own clock already stopped while
its agent waited on a person. The turn's did not: a team waiting on six
approvals was killed by the turn's clock after its 300 seconds, with
nobody told why (igni-core 1.0.16). Now the turn's timeout stops while
any approval of the turn waits, and the turn's elapsed time leaves the
wait out, so the tool gate does not stop the turn right after the
person answers. The streamed (app) turn and the headless turn alike.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from agno.metrics import RunMetrics
from agno.models.response import ToolExecution
from agno.run.agent import RunCompletedEvent, RunContentEvent, RunOutput
from agno.run.base import RunStatus
from agno.run.requirement import RunRequirement

from igni_core.backend.server import BackendServer
from igni_core.core.config.schemas.limits import LimitsConfig
from igni_core.core.config.settings_loader import SettingsLoader
from igni_core.core.limits import current_turn
from igni_core.core.limits.decision import LimitDecision
from igni_core.core.limits.turn_budget import TurnBudget
from igni_core.core.session.compaction.context_budget import ContextBudget
from igni_core.core.session.message_handler import MessageHandlerDeps, SessionMessageHandler
from igni_core.core.sub_agent_hitl import SubAgentHITLCoordinator
from igni_core.protocol import messages as msg

#: The turn's wall clock in these tests, and how long the person takes.
TURN_SECONDS = 1
PERSON_TAKES = 1.6


def _shell_call() -> RunRequirement:
    return RunRequirement(
        tool_execution=ToolExecution(
            tool_call_id="call-1",
            tool_name="run_shell_command",
            tool_args={"command": "make deploy"},
            requires_confirmation=True,
        )
    )


class _Sight:
    """What the turn's budget said once the person had answered."""

    def __init__(self) -> None:
        self.elapsed: float | None = None
        self.gate: LimitDecision | None = None

    def look(self) -> None:
        budget = current_turn.current()
        assert budget is not None
        self.elapsed = budget.elapsed_seconds
        self.gate = budget.admit("run_shell_command", {"command": "make deploy"})


async def _wait_for_the_person(coordinator: SubAgentHITLCoordinator, sight: _Sight) -> None:
    """A spawn's wait, as ``orchestrate_agent_stream`` waits: push, wait, drop."""
    requirement_id = await coordinator.push_requirement(
        _shell_call(), run_id="sub-run", agent_path=["architect"]
    )
    try:
        await coordinator.wait_resolved(requirement_id)
    finally:
        await coordinator.cleanup(requirement_id)
    sight.look()


async def _the_person_answers(coordinator: SubAgentHITLCoordinator) -> None:
    """The person looks at the request for longer than the turn's clock, then approves."""
    for _ in range(200):
        if coordinator.waiting_count:
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(PERSON_TAKES)
    for paused in coordinator.waiting_requests():
        for request in paused.requirements:
            await coordinator.resolve(request.requirement_id, "confirm")


class _TeamThatWaits:
    """The main team's run is a spawn waiting on its sub-agent's approval."""

    instructions: str | None = None
    db: Any = None

    def __init__(self, coordinator: SubAgentHITLCoordinator) -> None:
        self._coordinator = coordinator
        self.sight = _Sight()

    def arun(self, *_: Any, stream: bool = True, **__: Any) -> Any:
        return self._stream() if stream else self._output()

    async def _output(self) -> RunOutput:
        await _wait_for_the_person(self._coordinator, self.sight)
        return RunOutput(
            status=RunStatus.completed, content="DONE", metrics=RunMetrics(input_tokens=1)
        )

    async def _stream(self) -> AsyncIterator[Any]:
        await _wait_for_the_person(self._coordinator, self.sight)
        yield RunContentEvent(content="DONE", run_id="run-1")
        yield RunCompletedEvent(run_id="run-1")


async def test_the_app_s_turn_outlives_its_clock_while_the_person_decides(tmp_path: Path) -> None:
    backend = BackendServer(SettingsLoader.load(project_dir=tmp_path), project_dir=tmp_path)
    backend._session.settings.limits.max_turn_seconds = TURN_SECONDS
    coordinator = backend._session.sub_agent_hitl
    team = _TeamThatWaits(coordinator)
    backend._session.main_team = team  # type: ignore[assignment]

    answering = asyncio.create_task(_the_person_answers(coordinator))
    out = [m async for m in backend.run_message("delegate it")]
    await answering

    notices = [m.text for m in out if isinstance(m, msg.Info)]
    assert not [n for n in notices if "was stopped" in n], notices
    assert "DONE" in "".join(m.text for m in out if isinstance(m, msg.ContentDelta))
    assert team.sight.elapsed is not None and team.sight.elapsed < TURN_SECONDS
    assert team.sight.gate is not None and team.sight.gate.allowed, team.sight.gate


async def _never_compact(_tokens: int, _window: int) -> bool:
    return False


class _NoHooks:
    async def execute(self, **_: Any) -> Any:
        return SimpleNamespace(should_continue=True, message="")


async def test_the_headless_turn_outlives_its_clock_while_the_person_decides() -> None:
    coordinator = SubAgentHITLCoordinator()
    team = _TeamThatWaits(coordinator)
    errors: list[str] = []
    handler = SessionMessageHandler(
        MessageHandlerDeps(
            hooks=SimpleNamespace(executor=_NoHooks()),
            audit=SimpleNamespace(log=lambda _entry: None),
            display=SimpleNamespace(print_error=errors.append, print_info=errors.append),
            guardrail_runner=None,
            team_ref=lambda: team,
            pending_reminders_drain=list,
            compact_hook=_never_compact,
            ensure_mcp=None,
            session_id_ref=lambda: "s-1",
            budget=ContextBudget(window=100_000),
            limits=LimitsConfig(max_turn_seconds=TURN_SECONDS),
        )
    )

    answering = asyncio.create_task(_the_person_answers(coordinator))
    result = await handler._run_turn("delegate it", None)
    await answering

    assert result.failure is None, result.failure
    assert team.sight.elapsed is not None and team.sight.elapsed < TURN_SECONDS


async def test_a_turn_that_is_not_waiting_still_ends_at_its_clock(tmp_path: Path) -> None:
    """Control: the clock still bounds a turn that is working, not waiting."""

    class _Hangs:
        instructions: str | None = None
        db: Any = None

        async def arun(self, *_: Any, **__: Any) -> AsyncIterator[Any]:
            await asyncio.sleep(PERSON_TAKES * 3)
            yield RunContentEvent(content="DONE", run_id="run-1")

    backend = BackendServer(SettingsLoader.load(project_dir=tmp_path), project_dir=tmp_path)
    backend._session.settings.limits.max_turn_seconds = TURN_SECONDS
    backend._session.main_team = _Hangs()  # type: ignore[assignment]

    out = await asyncio.wait_for(_collect(backend.run_message("go")), PERSON_TAKES * 2)

    assert "DONE" not in "".join(m.text for m in out if isinstance(m, msg.ContentDelta))


async def _collect(stream: AsyncIterator[msg.Message]) -> list[msg.Message]:
    return [m async for m in stream]


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_elapsed_time_leaves_out_overlapping_waits_once() -> None:
    clock = _Clock()
    budget = TurnBudget(LimitsConfig(max_turn_seconds=100), clock=clock)

    clock.now = 10
    budget.begin_wait()
    clock.now = 20
    budget.begin_wait()  # a second member asks while the first waits
    clock.now = 30
    budget.end_wait()
    assert budget.waiting
    assert budget.elapsed_seconds == pytest.approx(10)
    clock.now = 50
    budget.end_wait()
    clock.now = 55

    assert not budget.waiting
    assert budget.elapsed_seconds == pytest.approx(15)
    assert budget.remaining_seconds == pytest.approx(85)
