"""What a team member has sent the model is never changed within its run.

A member of a broadcast team runs on Claude with signed thinking. Each
request it sends must start with every message of the request before it,
byte for byte — thinking and signature included — and every turn must go
back as the model wrote and signed it, or the Messages API refuses it
("Invalid signature in thinking block"). The run makes two consecutive
tool calls, a parallel pair, and a reply whose stream drops and is
retried: the dropped attempt is no part of the history.
"""

from __future__ import annotations

import json
from typing import Any

from igni_core.core.tools.orchestrate_modes import TeamMode
from igni_core.core.tools.orchestrate_stream_context import StreamContext
from igni_core.core.tools.orchestrate_streaming import run_team_streaming
from tests.anthropic_stub import Reply, StubMessagesApi
from tests.claude_team_rig import ShellLog, broadcast_team, database, delegate, member, shell

ARCHITECT = [
    Reply(thinking="look around", tool_use=shell("a1", "ls")),
    Reply(thinking="two at once", tool_uses=[shell("a2", "pwd"), shell("a3", "id")]),
    Reply(thinking="dropped reply", tool_use=shell("a4", "rm -rf build"), dropped=True),
    Reply(thinking="retried reply", tool_use=shell("a5", "git status")),
    Reply(thinking="one more", tool_use=shell("a6", "git log -1")),
    Reply(thinking="done", text="The architecture is sound."),
]
LEAD = [Reply(thinking="ask all", tool_use=delegate()), Reply(thinking="sum up", text="Reviewed.")]


def _wire(value: Any) -> str:
    """*value* as sent, less ``cache_control``: the cache's breakpoint moves with each request, the history does not."""
    return json.dumps(_unmarked(value), sort_keys=True)


def _unmarked(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _unmarked(v) for k, v in value.items() if k != "cache_control"}
    if isinstance(value, list):
        return [_unmarked(v) for v in value]
    return value


async def _run() -> tuple[list[list[dict[str, Any]]], ShellLog]:
    shell_log = ShellLog()
    db = database()
    with StubMessagesApi(*LEAD) as lead, StubMessagesApi(*ARCHITECT) as architect:
        team = broadcast_team(lead.url, [member("architect", architect.url, db, shell_log)], db)
        await run_team_streaming(
            StreamContext(
                runnable=team, task="review", agent_path=["t"], team_mode=TeamMode.BROADCAST
            )
        )
        return [r.body["messages"] for r in architect.messages], shell_log


async def test_each_request_extends_the_one_before_it_byte_for_byte() -> None:
    sent, _shell_log = await _run()

    assert len(sent) == len(ARCHITECT)
    for before, after in zip(sent, sent[1:], strict=False):
        assert [_wire(m) for m in after[: len(before)]] == [_wire(m) for m in before]
    written = [_wire(r.blocks()) for r in ARCHITECT[:-1] if not r.dropped]
    assert [_wire(m["content"]) for m in sent[-1] if m["role"] == "assistant"] == written


async def test_a_dropped_reply_neither_signs_the_turn_nor_runs_its_call() -> None:
    sent, shell_log = await _run()

    turns = [m["content"] for m in sent[-1] if m["role"] == "assistant"]
    thinking = [[b["thinking"] for b in turn if b["type"] == "thinking"] for turn in turns]
    assert thinking == [["look around"], ["two at once"], ["retried reply"], ["one more"]]
    assert "rm -rf build" not in shell_log.ran
    assert sorted(shell_log.ran) == sorted(["ls", "pwd", "id", "git status", "git log -1"])
    results = [
        block["tool_use_id"]
        for message in sent[-1]
        if message["role"] == "user"
        for block in message["content"]
        if block.get("type") == "tool_result"
    ]
    assert sorted(results) == ["a1", "a2", "a3", "a5", "a6"]
