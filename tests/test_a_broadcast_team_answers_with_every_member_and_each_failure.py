"""A broadcast team's answer carries every member's result and names each failed member.

The leader's answer read from the store is shorter than what the members
wrote, and a member whose run failed reached only the progress card: the
team ended COMPLETED and the parent never learned which member failed.
The parent now gets the leader's answer, each member's answer under the
header a ``spawn_agent`` result uses, and, for a failed member, the words
a failed ``spawn_agent`` answers with. The failed member's card ends as
an error, and the spawn's audit entry records the failure.
"""

from __future__ import annotations

from typing import Any

from igni_core.core.tools.orchestrate_events import AgentCompletedEvent
from igni_core.core.tools.orchestrate_modes import TeamMode
from igni_core.core.tools.orchestrate_spawn_team import TeamSpawn
from igni_core.core.tools.orchestrate_stream_context import StreamContext, StreamSinks
from igni_core.core.tools.orchestrate_streaming import run_team_streaming
from igni_core.core.tools.orchestrate_symbols import MEMBER_RUN_ERROR_TYPE
from tests.anthropic_stub import Reply, StubMessagesApi
from tests.claude_team_rig import ShellLog, broadcast_team, database, delegate, member, shell

REFUSAL = "messages.7.content.0: Invalid signature in thinking block"
EXPLORER_ANSWER = "Explorer found " + "x" * 3000
SECURITY_ANSWER = "Security found " + "y" * 3000


async def _run(mode: TeamMode | None) -> tuple[str, list[str], list[Any]]:
    shell_log = ShellLog()
    db = database()
    emitted: list[Any] = []
    lead_script = [Reply(thinking="ask", tool_use=delegate()), Reply(thinking="sum", text="Short.")]
    with (
        StubMessagesApi(*lead_script) as lead,
        StubMessagesApi(Reply(thinking="e", text=EXPLORER_ANSWER)) as explorer,
        StubMessagesApi(
            Reply(thinking="a", tool_use=shell("a1", "ls")), Reply(refusal=REFUSAL)
        ) as architect,
        StubMessagesApi(Reply(thinking="s", text=SECURITY_ANSWER)) as security,
    ):
        members = [
            member("explorer", explorer.url, db, shell_log),
            member("architect", architect.url, db, shell_log),
            member("security", security.url, db, shell_log),
        ]
        result, log = await run_team_streaming(
            StreamContext(
                runnable=broadcast_team(lead.url, members, db),
                task="review",
                agent_path=["t"],
                sinks=StreamSinks(on_progress=emitted.append),
                team_mode=mode,
            )
        )
    return result, log, emitted


async def test_every_member_answers_and_the_failed_one_is_named() -> None:
    result, _log, _emitted = await _run(TeamMode.BROADCAST)

    assert result.startswith("Short.\n\n")
    assert f"[Agent: explorer]\nResponse:\n{EXPLORER_ANSWER}" in result
    assert f"[Agent: security]\nResponse:\n{SECURITY_ANSWER}" in result
    assert "[Agent: architect]" not in result
    assert "Error running sub-agent 'architect': " in result
    assert REFUSAL in result.split("Error running sub-agent 'architect': ", 1)[1]


async def test_the_failed_member_ends_as_an_error_and_fails_the_spawn() -> None:
    _result, log, emitted = await _run(TeamMode.BROADCAST)

    errors = [e for e in emitted if isinstance(e, AgentCompletedEvent) and e.is_error]
    assert [e.agent_path for e in errors] == ["t.architect"]
    spawn = TeamSpawn.__new__(TeamSpawn)
    assert spawn._failure_type(log) == MEMBER_RUN_ERROR_TYPE
    assert spawn._failure_type([line for line in log if "RUN ERROR" not in line]) is None


async def test_outside_broadcast_only_the_failure_is_added() -> None:
    result, _log, _emitted = await _run(None)

    assert result.startswith("Short.\n\nError running sub-agent 'architect': ")
    assert "[Agent:" not in result
