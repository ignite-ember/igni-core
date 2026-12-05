"""Rolling prompt-cache breakpoints on a Claude conversation (``prompt_cache.py``).

Agno marks the system prompt and the last tool. The conversation, which a
coding turn grows by a tool call and its result every step, is marked by
:class:`PromptCacheBreakpoints`: its last block, where a request writes,
and the end of the request before, where that one wrote. Within
Anthropic's four breakpoints, never on a thinking block, never changing a
block in place, and all at one TTL.

The end-to-end half goes through an agent igni builds and the ``anthropic``
SDK, to :class:`~tests.anthropic_stub.StubMessagesApi`.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest
from agno.agent import Agent
from anthropic.types import TextBlock, ToolUseBlock

from igni_core.core.agents.schemas import AgentConstructorArgs
from igni_core.core.config.cloud_models import CloudModelEntry
from igni_core.core.config.llm_call_logger import LlmCallLogger
from igni_core.core.config.model_entry import ModelRegistryEntry
from igni_core.core.config.prompt_cache import PromptCacheBreakpoints
from igni_core.core.config.provider_builders import AnthropicBuilder
from tests.anthropic_stub import Reply, StubMessagesApi, ToolUse

FIVE = {"type": "ephemeral"}
HOUR = {"type": "ephemeral", "ttl": "1h"}


def text(value: str) -> dict[str, Any]:
    return {"type": "text", "text": value}


def tool_use(n: int) -> dict[str, Any]:
    return {"type": "tool_use", "id": f"toolu_{n}", "name": "read_file", "input": {"path": f"f{n}"}}


def tool_result(n: int) -> dict[str, Any]:
    return {"type": "tool_result", "tool_use_id": f"toolu_{n}", "content": f"contents {n}"}


def loop(steps: int) -> list[dict[str, Any]]:
    """A turn ``steps`` tool calls in: the question, then a call and its result each step."""
    messages: list[dict[str, Any]] = [{"role": "user", "content": [text("fix the bug")]}]
    for n in range(steps):
        messages.append({"role": "assistant", "content": [text("Reading."), tool_use(n)]})
        messages.append({"role": "user", "content": [tool_result(n)]})
    return messages


def marks(messages: list[Any]) -> list[tuple[int, int, dict[str, str]]]:
    """Every breakpoint as (message, block, cache_control)."""
    found = []
    for i, message in enumerate(messages):
        content = message["content"] if isinstance(message, dict) else message.content
        if isinstance(content, list):
            for j, block in enumerate(content):
                if isinstance(block, dict) and "cache_control" in block:
                    found.append((i, j, block["cache_control"]))
    return found


SYSTEM_AND_TOOLS = {
    "system": [{"type": "text", "text": "You are igni.", "cache_control": FIVE}],
    "tools": [{"name": "a"}, {"name": "b", "cache_control": FIVE}],
}


# ── Where the breakpoints go ──────────────────────────────────────


def test_a_tool_step_marks_its_result_and_the_message_the_step_before_ended_on() -> None:
    messages = loop(3)
    placed = PromptCacheBreakpoints().place(messages, **SYSTEM_AND_TOOLS)
    # The new tool result (message 6), and the result the request before ended on (message 4).
    assert marks(placed) == [(4, 0, FIVE), (6, 0, FIVE)]


def test_the_first_request_of_a_turn_marks_the_question_and_the_end_of_the_last_turn() -> None:
    messages = [
        {"role": "user", "content": [text("first")]},
        {"role": "assistant", "content": [text("done")]},
        {"role": "user", "content": [text("<system-context>now</system-context>"), text("next")]},
    ]
    placed = PromptCacheBreakpoints().place(messages, **SYSTEM_AND_TOOLS)
    assert marks(placed) == [(0, 0, FIVE), (2, 1, FIVE)]


def test_the_first_request_of_all_marks_only_its_end() -> None:
    placed = PromptCacheBreakpoints().place([{"role": "user", "content": [text("hi")]}])
    assert marks(placed) == [(0, 0, FIVE)]


def test_a_conversation_ending_on_a_reply_marks_it_and_the_question_before() -> None:
    messages = [
        {"role": "user", "content": [text("q")]},
        {"role": "assistant", "content": [text("a"), tool_use(1)]},
    ]
    assert marks(PromptCacheBreakpoints().place(messages)) == [(0, 0, FIVE), (1, 1, FIVE)]


def test_parallel_results_are_marked_on_the_last_one() -> None:
    messages = loop(1)
    messages[-1] = {"role": "user", "content": [tool_result(0), tool_result(1), tool_result(2)]}
    assert marks(PromptCacheBreakpoints().place(messages))[-1] == (2, 2, FIVE)


def test_a_thinking_block_or_empty_text_is_passed_over() -> None:
    messages = [
        {"role": "user", "content": [text("q")]},
        {
            "role": "assistant",
            "content": [text("before"), {"type": "thinking", "thinking": "", "signature": "s"}],
        },
        {"role": "user", "content": [text("a"), text("  ")]},
    ]
    placed = PromptCacheBreakpoints().place(messages)
    assert marks(placed) == [(0, 0, FIVE), (2, 0, FIVE)]
    assert "cache_control" not in placed[1]["content"][1]


def test_string_content_becomes_one_marked_text_block() -> None:
    placed = PromptCacheBreakpoints().place([{"role": "user", "content": "hello"}])
    assert placed == [
        {"role": "user", "content": [{"type": "text", "text": "hello", "cache_control": FIVE}]}
    ]


def test_an_sdk_block_is_sent_as_the_sdk_would_send_it_and_marked() -> None:
    use = ToolUseBlock(id="toolu_1", name="read_file", input={"path": "a"}, type="tool_use")
    messages = [
        {"role": "user", "content": [text("q")]},
        {"role": "assistant", "content": [TextBlock(text="r", type="text"), use]},
    ]
    placed = PromptCacheBreakpoints().place(messages)
    assert placed[1]["content"][1] == {
        "id": "toolu_1",
        "name": "read_file",
        "input": {"path": "a"},
        "type": "tool_use",
        "cache_control": FIVE,
    }
    # The text block before it is left as it was.
    assert placed[1]["content"][0] is messages[1]["content"][0]


# ── The limit of four ─────────────────────────────────────────────


@pytest.mark.parametrize(("earlier", "expected"), [(0, 2), (1, 2), (2, 2), (3, 1), (4, 0)])
def test_the_messages_get_what_system_and_tools_leave_of_four(earlier: int, expected: int) -> None:
    system = [{"type": "text", "text": f"s{n}", "cache_control": FIVE} for n in range(earlier)]
    placed = PromptCacheBreakpoints().place(loop(3), system=system)
    assert len(marks(placed)) == expected
    assert earlier + len(marks(placed)) <= PromptCacheBreakpoints.MAX_BREAKPOINTS


def test_when_only_one_fits_it_goes_on_the_new_end() -> None:
    system = [{"type": "text", "text": f"s{n}", "cache_control": FIVE} for n in range(3)]
    assert marks(PromptCacheBreakpoints().place(loop(3), system=system)) == [(6, 0, FIVE)]


def test_a_caller_s_own_breakpoints_are_left_alone() -> None:
    messages = loop(2)
    messages[1]["content"][0] = {**messages[1]["content"][0], "cache_control": FIVE}
    assert marks(PromptCacheBreakpoints().place(messages)) == [(1, 0, FIVE)]


# ── TTLs ──────────────────────────────────────────────────────────


def test_an_hour_marks_every_breakpoint_for_an_hour() -> None:
    system = [{"type": "text", "text": "s", "cache_control": HOUR}]
    placed = PromptCacheBreakpoints("1h").place(loop(2), system=system)
    assert [mark for *_, mark in marks(placed)] == [HOUR, HOUR]


def test_an_hour_after_a_five_minute_breakpoint_is_five_minutes() -> None:
    """A 1h entry may not follow a 5m one: Anthropic answers 400."""
    tools = [{"name": "a", "cache_control": FIVE}]
    placed = PromptCacheBreakpoints("1h").place(loop(2), tools=tools)
    assert [mark for *_, mark in marks(placed)] == [FIVE, FIVE]


# ── Nothing changes in place ──────────────────────────────────────


def test_the_messages_given_are_never_changed() -> None:
    messages = loop(3)
    before = copy.deepcopy(messages)
    placed = PromptCacheBreakpoints().place(messages, **SYSTEM_AND_TOOLS)
    assert messages == before
    assert placed is not messages
    assert marks(messages) == []


def test_marking_twice_gives_the_same_request() -> None:
    once = PromptCacheBreakpoints().place(loop(2))
    assert PromptCacheBreakpoints().place(once) == once


# ── Through an agent igni builds ──────────────────────────────────

MODEL_ID = "claude-opus-5-5"


@pytest.fixture(autouse=True)
def _no_ambient_anthropic_config(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"):
        monkeypatch.delenv(name, raising=False)


def build(url: str, **fields: Any) -> Any:
    row = ModelRegistryEntry.model_validate(
        {"provider": "anthropic", "model_id": MODEL_ID, "url": url, "api_key": "sk-test"} | fields
    )
    return AnthropicBuilder().build(row, cloud_token=None, llm_logger=LlmCallLogger())


def agent(model: Any, tools: list[Any]) -> Agent:
    args = AgentConstructorArgs(
        name="claude-test",
        model=model,
        description="",
        instructions=["You are igni."],
        tools=tools,
        num_history_runs=1,
        retries=0,
    )
    return Agent(**args.to_agno_kwargs())


def read_file(path: str) -> str:
    """Read a file."""
    return f"contents of {path}"


SCRIPT = (
    Reply(text="Reading.", tool_use=ToolUse(id="toolu_1", name="read_file", input={"path": "a"})),
    Reply(text="And b.", tool_use=ToolUse(id="toolu_2", name="read_file", input={"path": "b"})),
    Reply(text="Done."),
)


def every_mark(body: dict[str, Any]) -> list[dict[str, str]]:
    blocks = [*body.get("tools", []), *body.get("system", [])]
    blocks += [b for m in body["messages"] if isinstance(m["content"], list) for b in m["content"]]
    return [b["cache_control"] for b in blocks if isinstance(b, dict) and "cache_control" in b]


def message_marks(body: dict[str, Any]) -> list[tuple[int, str]]:
    return [
        (i, block["type"])
        for i, m in enumerate(body["messages"])
        for block in m["content"]
        if isinstance(block, dict) and "cache_control" in block
    ]


@pytest.mark.parametrize("stream", [False, True])
async def test_each_step_of_a_turn_reads_the_last_and_writes_its_own(stream: bool) -> None:
    with StubMessagesApi(*SCRIPT) as stub:
        run = agent(build(stub.url), [read_file]).arun("read a and b", stream=stream)
        if stream:
            async for _ in run:
                pass
        else:
            await run
    bodies = [r.body for r in stub.messages]
    assert len(bodies) == 3
    assert message_marks(bodies[0]) == [(0, "text")]
    assert message_marks(bodies[1]) == [(0, "text"), (2, "tool_result")]
    assert message_marks(bodies[2]) == [(2, "tool_result"), (4, "tool_result")]
    for body in bodies:
        assert body["system"][-1]["cache_control"] == FIVE
        assert body["tools"][-1]["cache_control"] == FIVE
        assert len(every_mark(body)) <= 4


async def test_an_hour_model_marks_tools_system_and_messages_for_an_hour() -> None:
    """Agno marks the last tool for five minutes whatever the system prompt's TTL: a 400."""
    with StubMessagesApi(*SCRIPT) as stub:
        await agent(build(stub.url, prompt_cache_ttl="1h"), [read_file]).arun("read a and b")
    counts = [len(every_mark(record.body)) for record in stub.messages]
    assert counts == [3, 4, 4]
    assert all(mark == HOUR for record in stub.messages for mark in every_mark(record.body))


async def test_with_prompt_caching_off_nothing_is_marked() -> None:
    with StubMessagesApi(*SCRIPT) as stub:
        await agent(build(stub.url, prompt_caching=False), [read_file]).arun("read a and b")
    assert all(every_mark(record.body) == [] for record in stub.messages)


# ── The TTL a server names ────────────────────────────────────────


def test_the_server_s_hour_reaches_the_model_entry() -> None:
    cloud = CloudModelEntry.model_validate(
        {"id": MODEL_ID, "api": "anthropic", "prompt_cache_ttl": "1h"}
    )
    row = ModelRegistryEntry.from_cloud_discovery(
        model_id=cloud.model_id,
        proxy_url="https://igni.example/v1",
        api=cloud.api,
        server_url="https://igni.example",
        prompt_cache_ttl=cloud.prompt_cache_ttl,
    )
    assert row.prompt_cache_ttl == "1h"
    assert AnthropicBuilder()._build_kwargs(row, cloud_token="t")["extended_cache_time"] is True


@pytest.mark.parametrize("sent", [None, "5m", "24h", 3600])
def test_an_older_server_or_an_unknown_ttl_is_five_minutes(sent: object) -> None:
    body: dict[str, Any] = {"id": MODEL_ID}
    if sent is not None:
        body["prompt_cache_ttl"] = sent
    assert CloudModelEntry.model_validate(body).prompt_cache_ttl == "5m"
