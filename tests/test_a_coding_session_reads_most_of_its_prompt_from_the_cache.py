"""How much of a coding session's prompt Claude's cache serves, before and after rolling breakpoints.

A five-turn coding session — a 5k-token system prompt, twenty tools,
several tool calls a turn reading files of up to 3k tokens, some of them
in parallel — is run through an agent built as igni builds the main one
(its history kept in a database across turns, every turn's datetime in
its message), against :class:`~tests.anthropic_stub.StubMessagesApi`.
Each request body it sends is then served by
:class:`~tests.prompt_cache_simulator.SimulatedPromptCache`, Anthropic's
documented caching rules, to count what the cache would have read.

The strategies compared: no caching; the system prompt and the tools only
(Agno's, what igni sent before); and those plus the rolling conversation
breakpoints, at five minutes and at an hour, with one twenty-minute pause
between turns. ``pytest -s`` prints the table.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from agno.agent import Agent
from agno.db.sqlite import SqliteDb

from igni_core.core.agents.schemas import AgentConstructorArgs
from igni_core.core.config.llm_call_logger import LlmCallLogger
from igni_core.core.config.model_entry import ModelRegistryEntry
from igni_core.core.config.provider_builders import AnthropicBuilder
from tests.anthropic_stub import Reply, StubMessagesApi, ToolUse
from tests.logging_state import LoggingState
from tests.prompt_cache_simulator import SessionCacheUse, SimulatedPromptCache

MODEL_ID = "claude-opus-5-5"
SYSTEM_PROMPT = " ".join(
    f"Rule {n}: when you change code, read it first, keep the change small, and run the tests."
    for n in range(230)
)
TOOL_NAMES = [
    "read_file", "write_file", "edit_file", "list_dir", "glob", "grep", "run_shell",
    "run_tests", "git_status", "git_diff", "git_log", "web_fetch", "web_search",
    "todo_write", "ask_user", "spawn_agent", "read_document", "lsp_definition",
    "lsp_references", "notebook_edit",
]  # fmt: skip

#: Each turn: its question, then its steps — the files each step reads, several at once in parallel.
SESSION: list[tuple[str, list[list[tuple[str, int]]]]] = [
    ("Why does the login test fail?", [[("auth/login.py", 9000)], [("tests/test_login.py", 6000)],
     [("auth/session.py", 7000), ("auth/tokens.py", 5000)], [("pytest -k login", 3000)]]),
    ("Fix it.", [[("auth/login.py", 1200)], [("pytest -k login", 2500)], [("git diff", 2000)]]),
    ("Also handle expired tokens.", [[("auth/tokens.py", 5000)], [("auth/tokens.py", 900)],
     [("tests/test_tokens.py", 8000)], [("tests/test_tokens.py", 1000)], [("pytest", 12000)]]),
    ("Update the docs.", [[("docs/auth.md", 6000)], [("docs/auth.md", 1500)]]),
    ("Run everything once more and summarise.", [[("pytest", 12000)], [("git diff", 4000), ("git log", 3000)],
     [("ruff check", 1500)]]),
]  # fmt: skip

#: Seconds between one turn's last request and the next turn's first: one long pause.
TURN_GAPS = [90.0, 120.0, 1200.0, 60.0]
#: Seconds each step of a turn takes, model and tool together.
STEP_SECONDS = 20.0


def content_of(target: str, size: int, step: int) -> str:
    line = f"{target} line {{n}}: some code or output that the tool returned at step {step}.\n"
    out = "".join(line.format(n=n) for n in range(size // len(line) + 1))
    return out[:size]


def tools(results: dict[str, str]) -> list[Any]:
    def make(name: str) -> Any:
        def tool(target: str) -> str:
            return results[target]

        tool.__name__ = tool.__qualname__ = name
        tool.__doc__ = (
            f"{name.replace('_', ' ').capitalize()}. "
            + "Use it when the task needs it; say what you expect to find before you call it. " * 18
            + "\n\nArgs:\n    target: The file, command or query it acts on."
        )
        return tool

    return [make(name) for name in TOOL_NAMES]


def script() -> tuple[list[Reply], dict[str, str]]:
    replies: list[Reply] = []
    results: dict[str, str] = {}
    call = 0
    for _question, steps in SESSION:
        for step in steps:
            uses = []
            for target, size in step:
                call += 1
                key = f"{target}#{call}"
                results[key] = content_of(target, size, call)
                uses.append(
                    ToolUse(
                        id=f"toolu_{call:03d}", name=TOOL_NAMES[call % 7], input={"target": key}
                    )
                )
            replies.append(Reply(text="Let me look.", tool_use=uses[0], tool_uses=uses[1:]))
        replies.append(Reply(text="Here is what I found and changed. " * 20))
    return replies, results


async def replay(
    tmp_path: Path, *, caching: bool, conversation: bool, ttl: str = "5m"
) -> list[dict[str, Any]]:
    """The request bodies the session sends with one strategy."""
    replies, results = script()
    with StubMessagesApi(*replies) as stub:
        row = ModelRegistryEntry.model_validate(
            {
                "provider": "anthropic",
                "model_id": MODEL_ID,
                "url": stub.url,
                "api_key": "sk-test",
                "max_tokens": 4096,
                "prompt_caching": caching,
                "prompt_cache_ttl": ttl,
            }
        )
        model = AnthropicBuilder().build(row, cloud_token=None, llm_logger=LlmCallLogger())
        model.cache_messages = caching and conversation
        args = AgentConstructorArgs(
            name="igni",
            model=model,
            description="",
            instructions=[SYSTEM_PROMPT],
            tools=tools(results),
            num_history_runs=10000,
            retries=0,
            db=SqliteDb(db_file=str(tmp_path / f"{caching}-{conversation}-{ttl}.db")),
        )
        agent = Agent(**args.to_agno_kwargs(), add_history_to_context=True, session_id="s1")
        for n, (question, _steps) in enumerate(SESSION):
            prompt = f"<system-context>Current datetime: 2026-12-05 10:{n:02d} CET</system-context>\n{question}"
            async for _ in agent.arun(prompt, stream=True):
                pass
        return [record.body for record in stub.messages]


def served(bodies: list[dict[str, Any]]) -> SessionCacheUse:
    """Each body served in order, at the time the session would send it."""
    cache = SimulatedPromptCache(min_tokens=1024)
    use = SessionCacheUse()
    at = 0.0
    index = 0
    for turn, (_question, steps) in enumerate(SESSION):
        for _request in range(len(steps) + 1):
            use.requests.append(cache.serve(bodies[index], at=at))
            index += 1
            at += STEP_SECONDS
        if turn < len(TURN_GAPS):
            at += TURN_GAPS[turn]
    assert index == len(bodies)
    return use


@pytest.fixture(scope="module")
def strategies(tmp_path_factory: pytest.TempPathFactory) -> dict[str, SessionCacheUse]:
    import asyncio

    tmp = tmp_path_factory.mktemp("cache")
    plans = {
        "no caching": {"caching": False, "conversation": False},
        "system + tools (before)": {"caching": True, "conversation": False},
        "+ conversation, 5m (after)": {"caching": True, "conversation": True},
        "+ conversation, 1h": {"caching": True, "conversation": True, "ttl": "1h"},
    }
    # Module-scoped, so outside the per-test logging snapshot: the agents' loggers are put back here.
    state = LoggingState.take()
    try:
        out = {name: served(asyncio.run(replay(tmp, **plan))) for name, plan in plans.items()}  # type: ignore[arg-type]
    finally:
        state.restore()
    print(
        "\n\nstrategy                     requests  prompt tokens  cache read  read %  input cost"
    )
    for name, use in out.items():
        print(
            f"{name:<28} {len(use.requests):>8} {use.prompt:>14,} {use.read:>11,}"
            f" {use.read_fraction:>6.1%} {use.relative_cost:>10.1%}"
        )
    return out


def test_without_caching_nothing_is_read(strategies: dict[str, SessionCacheUse]) -> None:
    assert strategies["no caching"].read == 0


def test_caching_only_the_system_prompt_and_tools_reads_a_minority(
    strategies: dict[str, SessionCacheUse],
) -> None:
    assert strategies["system + tools (before)"].read_fraction < 0.5


def test_the_conversation_breakpoints_read_most_of_every_prompt(
    strategies: dict[str, SessionCacheUse],
) -> None:
    after = strategies["+ conversation, 5m (after)"]
    assert after.read_fraction > 0.8
    assert after.relative_cost < strategies["system + tools (before)"].relative_cost / 2


def test_every_request_reads_all_the_request_before_sent_but_after_the_long_pause(
    strategies: dict[str, SessionCacheUse],
) -> None:
    requests = strategies["+ conversation, 5m (after)"].requests
    after_pause = sum(len(steps) + 1 for _q, steps in SESSION[:3])
    for n in range(1, len(requests)):
        if n != after_pause:
            assert requests[n].read >= requests[n - 1].prompt, n
    assert requests[after_pause].read == 0


def test_an_hour_keeps_the_conversation_across_a_twenty_minute_pause(
    strategies: dict[str, SessionCacheUse],
) -> None:
    assert strategies["+ conversation, 1h"].read > strategies["+ conversation, 5m (after)"].read
