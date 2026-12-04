"""A spawned agent that paused for an approval answers with everything it wrote.

Agno starts a fresh answer for each model call and stores it as the run's
content, so a run continued after an approval stores only what the agent
wrote after it. The spawn's answer was read from that copy, so the parent
got 5009 of the 8015 characters the agent streamed. The answer is now the
text the agent streamed, as an unpaused run already answers.
"""

from __future__ import annotations

import asyncio
from typing import Any

from agno.agent import Agent
from agno.tools import tool

from igni_core.core.sub_agent_hitl import SubAgentHITLCoordinator
from igni_core.core.tools.orchestrate_registry import SubAgentRegistry
from igni_core.core.tools.orchestrate_stream_context import StreamContext, StreamSinks
from igni_core.core.tools.orchestrate_streaming import run_agent_streaming
from igni_core.protocol.schemas.enums import HITLAction
from tests.anthropic_stub import Reply, StubMessagesApi, ToolUse
from tests.claude_team_rig import database, model

BEFORE = "Plan: " + "a" * 3000
AFTER = "Summary: " + "b" * 5000


@tool(requires_confirmation=True)
def deploy(target: str) -> str:
    """Deploy ``target``."""
    return f"deployed {target}"


def ping(target: str) -> str:
    """Ping ``target``."""
    return f"pong {target}"


async def _approve_each(coordinator: SubAgentHITLCoordinator) -> None:
    """Answer every question the spawn asks, as the person does."""
    while True:
        for handle in coordinator.list_new_pending():
            await coordinator.resolve(handle.requirement_id, HITLAction.CONFIRM)
        await asyncio.sleep(0.01)


async def _run(tool_name: str, tools: list[Any]) -> tuple[str, Any]:
    coordinator = SubAgentHITLCoordinator()
    approver = asyncio.create_task(_approve_each(coordinator))
    call = ToolUse(id="g1", name=tool_name, input={"target": "x"})
    try:
        with StubMessagesApi(Reply(text=BEFORE, tool_use=call), Reply(text=AFTER)) as api:
            agent = Agent(
                name="deployer", model=model(api.url), tools=tools, db=database(), telemetry=False
            )
            result, _log = await run_agent_streaming(
                StreamContext(
                    runnable=agent,
                    task="ship it",
                    agent_path=["deployer"],
                    sinks=StreamSinks(
                        hitl_coordinator=coordinator, subagent_registry=SubAgentRegistry()
                    ),
                )
            )
            stored = await agent.aget_last_run_output(session_id=agent.session_id)
    finally:
        approver.cancel()
    return result, stored


async def test_a_continued_spawn_answers_with_all_it_streamed() -> None:
    result, stored = await _run("deploy", [deploy])

    assert stored.content == AFTER  # the store's copy lost what came before the pause
    assert result == BEFORE + AFTER


async def test_an_unpaused_spawn_answers_as_before() -> None:
    result, stored = await _run("ping", [ping])

    assert stored.content == BEFORE + AFTER
    assert result == BEFORE + AFTER
