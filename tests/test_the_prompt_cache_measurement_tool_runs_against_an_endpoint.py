"""``tools/measure_prompt_cache.py``, the live measurement handed to whoever holds a Claude key.

Run here against :class:`~tests.anthropic_stub.StubMessagesApi`: it sends
the same session in both modes, marks the conversation only in the second,
reads the key from the variable it is named and never prints it, and ends
on the one-line summary to paste back. Nothing is written outside its
temporary project, which is gone afterwards.
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

import pytest

from tests.anthropic_stub import Reply, StubMessagesApi
from tools import measure_prompt_cache as tool

KEY = "sk-test-not-to-be-printed"


def _message_marks(body: dict[str, Any]) -> int:
    return sum(
        1
        for message in body["messages"]
        if isinstance(message["content"], list)
        for block in message["content"]
        if isinstance(block, dict) and "cache_control" in block
    )


@pytest.fixture(autouse=True)
def _key(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("MEASURE_KEY", KEY)


async def test_it_replays_the_session_in_both_modes_and_sums_it_up(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with StubMessagesApi(Reply(text="ok")) as stub:
        code = await tool.main(
            [
                "--base-url",
                stub.url,
                "--api-key-env",
                "MEASURE_KEY",
                "--model",
                "claude-opus-5-5",
                "--turns",
                "2",
                "--yes",
            ]
        )
    out = capsys.readouterr().out
    bodies = [r.body for r in stub.messages]
    per_mode = len(bodies) // 2

    assert code == 0
    assert per_mode == sum(len(steps) + 1 for _q, steps in tool.SESSION[:2])
    before, after = bodies[:per_mode], bodies[per_mode:]
    # Same session both times, but each mode's system prompt is its own, so neither reads the other's cache.
    assert before[0]["system"] != after[0]["system"]
    assert all(_message_marks(b) == 0 for b in before)
    assert all(_message_marks(b) >= 1 for b in after)
    assert all(b["max_tokens"] == 256 for b in bodies)
    assert {r.headers.get("x-api-key") for r in stub.messages} == {KEY}
    assert KEY not in out
    assert "SUMMARY model=claude-opus-5-5 ttl=5m turns=2" in out


async def test_an_hour_marks_every_breakpoint_for_an_hour(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with StubMessagesApi(Reply(text="ok")) as stub:
        await tool.main(
            [
                "--base-url",
                stub.url,
                "--api-key-env",
                "MEASURE_KEY",
                "--model",
                "m",
                "--turns",
                "1",
                "--ttl",
                "1h",
                "--yes",
            ]
        )
    last = stub.messages[-1].body
    assert last["tools"][-1]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    assert last["system"][-1]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}


async def test_foundry_s_key_header_is_sent_too(capsys: pytest.CaptureFixture[str]) -> None:
    with StubMessagesApi(Reply(text="ok")) as stub:
        await tool.main(
            [
                "--base-url",
                stub.url,
                "--api-key-env",
                "MEASURE_KEY",
                "--model",
                "d",
                "--turns",
                "1",
                "--foundry-key-header",
                "--yes",
            ]  # fmt: skip
        )
    assert {r.headers.get("api-key") for r in stub.messages} == {KEY}
    assert KEY not in capsys.readouterr().out


async def test_without_the_key_or_a_yes_nothing_is_sent(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with StubMessagesApi(Reply(text="ok")) as stub:
        monkeypatch.delenv("MEASURE_KEY")
        unset = await tool.main(
            ["--base-url", stub.url, "--api-key-env", "MEASURE_KEY", "--model", "m", "--yes"]
        )
        monkeypatch.setenv("MEASURE_KEY", KEY)
        monkeypatch.setattr("builtins.input", lambda _prompt: "n")
        declined = await tool.main(
            ["--base-url", stub.url, "--api-key-env", "MEASURE_KEY", "--model", "m"]
        )
    assert (unset, declined) == (2, 1)
    assert stub.messages == []
    assert "Nothing sent." in capsys.readouterr().out


async def test_its_project_is_gone_afterwards(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    with StubMessagesApi(Reply(text="ok")) as stub:
        await tool.main(
            [
                "--base-url",
                stub.url,
                "--api-key-env",
                "MEASURE_KEY",
                "--model",
                "m",
                "--turns",
                "1",
                "--yes",
            ]
        )
    assert list(tmp_path.iterdir()) == []
