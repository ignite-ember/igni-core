"""A team's pause reaches the person as one request, however many members asked.

A ``spawn_team`` broadcast of three members, each pausing on shell
commands, pushed its six questions one at a time; the relay woke after
each push, so the app was sent six requests in five ``RunPaused``
batches (igni-core 1.0.16). Every question of one pause now goes out
in a single ``RunPaused``.

The team's real stream handler, the real coordinator and the
multiplexer's real relay; only the Agno team is a script.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import MagicMock

import pytest
from agno.models.response import ToolExecution
from agno.run import agent as agent_ev
from agno.run import team as team_ev
from agno.run.requirement import RunRequirement

from igni_core.backend.hitl_stream_mux import HITLStreamMultiplexer
from igni_core.backend.schemas_pause import MuxEvent, SubagentPause
from igni_core.core.sub_agent_hitl import SubAgentHITLCoordinator
from igni_core.core.tools.orchestrate_agent_stream import SubAgentStreamHandler
from igni_core.core.tools.orchestrate_registry import SubAgentRegistry
from igni_core.core.tools.orchestrate_stream_context import StreamContext, StreamSinks
from igni_core.core.tools.orchestrate_team_stream import TeamStreamHandler

MEMBERS = ["security", "style", "tests"]


def _requirement(member: str, n: int) -> RunRequirement:
    requirement = RunRequirement(
        tool_execution=ToolExecution(
            tool_name="run_shell_command",
            tool_args={"command": f"make check-{member}-{n}"},
            tool_call_id=f"c-{member}-{n}",
            requires_confirmation=True,
        )
    )
    requirement.member_agent_name = member
    return requirement


class _Runnable:
    """An Agno run that pauses once, then completes when continued."""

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


def _sinks(coordinator: SubAgentHITLCoordinator) -> StreamSinks:
    return StreamSinks(
        on_progress=lambda _event: None,
        event_appender=None,
        hitl_coordinator=coordinator,
        subagent_registry=SubAgentRegistry(),
    )


async def _relayed_pauses(
    coordinator: SubAgentHITLCoordinator, handler: Any, expected: int
) -> list[SubagentPause]:
    """Run ``handler`` with the multiplexer's relay; answer everything once ``expected`` are asked."""
    queue: asyncio.Queue[MuxEvent] = asyncio.Queue()
    mux = HITLStreamMultiplexer(MagicMock(), MagicMock(), MagicMock(), MagicMock())
    relay = asyncio.create_task(mux._drain_subagent_hitl(coordinator, queue))
    running = asyncio.create_task(handler.run())
    pauses: list[SubagentPause] = []
    try:
        while sum(len(p.entries) for p in pauses) < expected:
            event = await asyncio.wait_for(queue.get(), 5)
            assert isinstance(event, SubagentPause)
            pauses.append(event)
        # Anything a slower relay would still split off arrives now.
        await asyncio.sleep(0.05)
        while not queue.empty():
            event = queue.get_nowait()
            if isinstance(event, SubagentPause):
                pauses.append(event)
        for pause in pauses:
            for handle in pause.entries:
                await coordinator.resolve(handle.requirement_id, "confirm")
        await asyncio.wait_for(running, 5)
    finally:
        relay.cancel()
        running.cancel()
    return pauses


@pytest.mark.asyncio
async def test_six_questions_from_three_members_are_one_run_paused() -> None:
    coordinator = SubAgentHITLCoordinator()
    reqs = [_requirement(member, n) for member in MEMBERS for n in (1, 2)]
    runnable = _Runnable(
        team_ev.RunPausedEvent(run_id="team-run", session_id="s", requirements=reqs),
        team_ev.RunCompletedEvent(content="done"),
    )
    handler = TeamStreamHandler(
        StreamContext(
            runnable=runnable,
            task="review it",
            agent_path=["review-team"],
            card_id="",
            sinks=_sinks(coordinator),
        )
    )

    pauses = await _relayed_pauses(coordinator, handler, expected=6)

    assert len(pauses) == 1, [len(p.entries) for p in pauses]
    paused = pauses[0].run_paused()
    assert len(paused.requirements) == 6
    assert sorted(tuple(r.agent_path) for r in paused.requirements) == sorted(
        ("review-team", member) for member in MEMBERS for _ in (1, 2)
    )
    assert all(r.confirmation for r in reqs)
    assert len(runnable.continued) == 1


@pytest.mark.asyncio
async def test_a_spawned_agent_s_pause_of_three_calls_is_one_run_paused() -> None:
    coordinator = SubAgentHITLCoordinator()
    reqs = [_requirement("explorer", n) for n in (1, 2, 3)]
    runnable = _Runnable(
        agent_ev.RunPausedEvent(run_id="agent-run", session_id="s", requirements=reqs),
        agent_ev.RunCompletedEvent(content="done"),
    )
    handler = SubAgentStreamHandler(
        StreamContext(
            runnable=runnable,
            task="look around",
            agent_path=["explorer"],
            card_id="",
            sinks=_sinks(coordinator),
        )
    )

    pauses = await _relayed_pauses(coordinator, handler, expected=3)

    assert [len(p.entries) for p in pauses] == [3]


@pytest.mark.asyncio
async def test_a_single_push_still_reaches_the_relay_on_its_own() -> None:
    coordinator = SubAgentHITLCoordinator()

    requirement_id = await coordinator.push_requirement(
        _requirement("security", 1), run_id="r", agent_path=["review-team", "security"]
    )

    assert coordinator.new_arrival.is_set()
    (handle,) = coordinator.list_new_pending()
    assert handle.requirement_id == requirement_id
    assert handle.entry.agent_path == ["review-team", "security"]
