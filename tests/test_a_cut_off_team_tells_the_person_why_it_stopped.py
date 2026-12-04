"""A team that is cut off closes its card with the reason, for the person.

When the turn's clock killed a team waiting on approvals, the team's
card stayed open with nothing on it: the spawn's cancellation branch
fired the ``SubagentStop`` hook and nothing else, so the app was never
told the team had stopped, or why (igni-core 1.0.16). A cut-off spawn
now ends its card with a ``run_error`` carrying a person-facing reason
and an ``agent_completed`` marked as an error. What the model is told
is unchanged.

The real ``TeamSpawn`` over the real team stream handler and
coordinator; only the Agno team is a script.
"""

from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace
from typing import Any

from agno.models.response import ToolExecution
from agno.run import team as team_ev
from agno.run.requirement import RunRequirement

from igni_core.core.config.schemas.limits import LimitsConfig
from igni_core.core.limits.turn_budget import TurnBudget
from igni_core.core.sub_agent_hitl import SubAgentHITLCoordinator
from igni_core.core.tools.orchestrate_budget import SpawnBudget
from igni_core.core.tools.orchestrate_events import (
    AgentCompletedEvent,
    OrchestrateEvent,
    RunErrorEvent,
)
from igni_core.core.tools.orchestrate_modes import TeamMode
from igni_core.core.tools.orchestrate_registry import SubAgentRegistry
from igni_core.core.tools.orchestrate_spawn_team import TeamSpawn
from igni_core.core.tools.orchestrate_spawn_types import (
    OrchestrateScope,
    SpawnContext,
    SpawnDeps,
    SpawnWiring,
)
from igni_core.core.tools.orchestrate_stream_context import StreamSinks
from igni_core.core.tools.orchestrate_streaming import run_team_streaming

LABEL = "team(broadcast:security,tests)"


def _shell(member: str) -> RunRequirement:
    requirement = RunRequirement(
        tool_execution=ToolExecution(
            tool_name="run_shell_command",
            tool_args={"command": f"make {member}"},
            tool_call_id=f"c-{member}",
            requires_confirmation=True,
        )
    )
    requirement.member_agent_name = member
    return requirement


class _Runnable:
    """A team run that pauses on ``reqs``, or works for ever when there are none."""

    def __init__(self, reqs: list[RunRequirement]) -> None:
        self._reqs = reqs

    def arun(self, task: str, *, stream: bool = True, stream_events: bool = False) -> Any:
        return self._play()

    def acontinue_run(self, run_response: Any = None, **kwargs: Any) -> Any:
        return self._play()

    async def _play(self) -> Any:
        if not self._reqs:
            await asyncio.Event().wait()
        yield team_ev.RunPausedEvent(run_id="team-run", session_id="s", requirements=self._reqs)

    async def aget_run_output(self, *, run_id: str, session_id: str) -> Any:
        return None

    async def aget_last_run_output(self, *, session_id: str) -> Any:
        return None


class _Spawn(TeamSpawn):
    """``spawn_team`` with its team already built."""

    def __init__(self, context: SpawnContext, runnable: _Runnable) -> None:
        super().__init__(context=context, names=["security", "tests"], mode="broadcast")
        self._runnable = runnable

    def _build(self) -> str | None:
        state = self._state
        state.team, state.mode, state.team_label = self._runnable, TeamMode.BROADCAST, LABEL
        return None


def _spawn(
    coordinator: SubAgentHITLCoordinator,
    events: list[OrchestrateEvent],
    reqs: list[RunRequirement],
    *,
    spawn_timeout: float = 3600,
) -> _Spawn:
    context = SpawnContext(
        scope=OrchestrateScope(
            pool=SimpleNamespace(),
            settings=SimpleNamespace(orchestration=SimpleNamespace(sub_team_timeout=spawn_timeout)),
            budget=SpawnBudget(max_agents=10),
            current_depth=0,
            max_depth=3,
            project_dir=None,
        ),
        wiring=SpawnWiring(
            session_id="sess-1",
            sinks=StreamSinks(
                on_progress=events.append,
                event_appender=None,
                hitl_coordinator=coordinator,
                subagent_registry=SubAgentRegistry(),
            ),
        ),
        deps=SpawnDeps(
            agent_streamer=lambda context: None,
            team_streamer=run_team_streaming,
            team_factory=lambda spec: None,
            model_registry_factory=lambda settings: None,
            nested_toolkit_factory=lambda spec: None,
        ),
        task="review it",
    )
    return _Spawn(context, _Runnable(reqs))


def _card_end(events: list[OrchestrateEvent]) -> tuple[list[str], list[bool]]:
    """The reasons the card was closed with, and whether each completion was an error."""
    errors = [e.error for e in events if isinstance(e, RunErrorEvent) and e.agent_path == LABEL]
    completed = [
        e.is_error for e in events if isinstance(e, AgentCompletedEvent) and e.agent_path == LABEL
    ]
    return errors, completed


async def test_a_team_cancelled_while_its_approvals_wait_says_how_many_were_never_answered() -> (
    None
):
    coordinator = SubAgentHITLCoordinator()
    events: list[OrchestrateEvent] = []
    running = asyncio.create_task(
        _spawn(coordinator, events, [_shell("security"), _shell("tests")]).run()
    )
    for _ in range(200):
        if coordinator.waiting_count:
            break
        await asyncio.sleep(0.01)
    assert coordinator.waiting_count

    running.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await running

    assert _card_end(events) == (["Stopped: 2 approvals were never answered."], [True])
    assert not coordinator.has_unresolved()


async def test_a_team_the_turn_s_clock_cut_off_says_so() -> None:
    from igni_core.core.limits.turn_clock import TurnClock

    coordinator = SubAgentHITLCoordinator()
    events: list[OrchestrateEvent] = []
    budget = TurnBudget(LimitsConfig(max_turn_seconds=1))

    timed_out = False
    try:
        async with TurnClock.running(budget):
            await _spawn(coordinator, events, []).run()
    except TimeoutError:
        timed_out = True

    assert timed_out
    assert _card_end(events) == (["Stopped: the turn reached its time limit."], [True])


async def test_a_team_past_its_own_timeout_closes_its_card_and_tells_the_model_as_before() -> None:
    coordinator = SubAgentHITLCoordinator()
    events: list[OrchestrateEvent] = []

    told = await _spawn(coordinator, events, [], spawn_timeout=0.05).run()

    assert told == f"Sub-team {LABEL!r} exceeded spawn timeout (0.05s) and was aborted."
    assert _card_end(events) == (["Stopped: the agent reached its time limit."], [True])
