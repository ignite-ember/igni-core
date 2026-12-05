"""A team that paused for an approval answers with everything it wrote.

Agno empties a team's stored answer when it continues the run after a
member's pause, and a member's when that member continues: the stored
copies then hold only what was written after the approval. The team's
answer was read from that copy, so the parent got the shorter text
(5108 of 8549 characters streamed, igni-core 1.0.17). The answer is
now the text the team and each member streamed, as an unpaused run
already answers.
"""

from __future__ import annotations

from typing import Any

from agno.agent import Agent
from agno.tools import tool

from igni_core.core.tools.orchestrate_modes import TeamMode
from igni_core.core.tools.orchestrate_registry import SubAgentRegistry
from igni_core.core.tools.orchestrate_stream_context import StreamContext, StreamSinks
from igni_core.core.tools.orchestrate_streaming import run_team_streaming
from tests.anthropic_stub import Reply, StubMessagesApi, ToolUse
from tests.claude_team_rig import broadcast_team, database, delegate, model

BEFORE = "Plan: " + "a" * 3000
AFTER = "Summary: " + "b" * 5000
MEMBER_BEFORE = "Deploying first. "
MEMBER_AFTER = "Deployed and checked."


class _Approver:
    """A session policy that approves every call a member asks about."""

    unattended = False

    def settle_by_policy(self, requirements: list[Any]) -> list[Any]:
        for requirement in requirements:
            requirement.confirm()
        return []

    async def forget_spawn(self, run_id: str) -> None:
        pass


@tool(requires_confirmation=True)
def deploy(target: str) -> str:
    """Deploy ``target``."""
    return f"deployed {target}"


async def _run(*, gated: bool) -> tuple[str, Any]:
    db = database()
    member_script = (
        [
            Reply(
                text=MEMBER_BEFORE, tool_use=ToolUse(id="g1", name="deploy", input={"target": "x"})
            ),
            Reply(text=MEMBER_AFTER),
        ]
        if gated
        else [Reply(text=MEMBER_BEFORE + MEMBER_AFTER)]
    )
    with (
        StubMessagesApi(Reply(text=BEFORE, tool_use=delegate()), Reply(text=AFTER)) as lead,
        StubMessagesApi(*member_script) as deployer,
    ):
        worker = Agent(
            name="deployer", model=model(deployer.url), tools=[deploy], db=db, telemetry=False
        )
        team = broadcast_team(lead.url, [worker], db)
        result, _log = await run_team_streaming(
            StreamContext(
                runnable=team,
                task="ship it",
                agent_path=["t"],
                sinks=StreamSinks(
                    hitl_coordinator=_Approver(), subagent_registry=SubAgentRegistry()
                ),
                team_mode=TeamMode.BROADCAST,
            )
        )
        stored = await team.aget_last_run_output(session_id=team.session_id)
    return result, stored


async def test_a_continued_team_answers_with_all_it_streamed() -> None:
    result, stored = await _run(gated=True)

    assert stored.content == AFTER  # the store's copy lost what came before the pause
    assert result == (
        f"{BEFORE}{AFTER}\n\n[Agent: deployer]\nResponse:\n{MEMBER_BEFORE}{MEMBER_AFTER}"
    )


async def test_an_unpaused_team_answers_as_before() -> None:
    result, stored = await _run(gated=False)

    assert stored.content == BEFORE + AFTER
    assert result == (
        f"{BEFORE}{AFTER}\n\n[Agent: deployer]\nResponse:\n{MEMBER_BEFORE}{MEMBER_AFTER}"
    )
