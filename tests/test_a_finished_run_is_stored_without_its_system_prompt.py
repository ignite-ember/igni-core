"""A finished run is stored without its system prompt; the model is shown the same.

Agno copied the whole system prompt into every run it stored (~52 KB of a
~57 KB run) and read every run back on each turn. A finished run is now
stored with a placeholder that keeps the prompt's length. The model must
not notice: a chat played twice, once storing runs as before and once
storing them slim, shows the model byte-identical requests on every call —
a plain turn, a tool turn, a sub-agent's turn, a turn paused on an
approval that a restarted backend continues from storage, and a turn
after the restart.

The real backend, agent, tools, approvals and database; only the model is
a script.
"""

from __future__ import annotations

import itertools
import json
import re
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from agno.metrics import MessageMetrics
from agno.models.message import Message
from agno.models.response import ModelResponse
from agno.run.agent import RunOutput
from agno.run.base import RunStatus
from agno.run.team import TeamRunOutput

from igni_core.backend import prompt_builder
from igni_core.core.config.models import ModelRegistry
from igni_core.core.hooks import untrusted
from igni_core.core.session.persistence.stored_runs import StoredRuns
from igni_core.core.session.system_prompt_placeholder import SystemPromptPlaceholder
from igni_core.protocol import messages as msg
from tests.test_a_message_sent_during_a_turn_is_read_after_it import Rig, ScriptedModel

NOT_SENT = ("id", "created_at", "metrics")
"""What a request message carries that is never sent: its id, its clock, its timings."""

PROMPT = "You are igni. " * 400


class FixedClock(datetime):
    """The clock the turns are stamped with, the same in both plays."""

    @classmethod
    def now(cls, tz: Any = None) -> FixedClock:  # type: ignore[override]
        return cls(2026, 12, 6, 12, 0, tzinfo=tz)


class Recorder:
    """The scripted model: answers by the last message, and records every request whole."""

    def __init__(self, *, measured: bool = True) -> None:
        self.requests: list[list[dict[str, Any]]] = []
        self.measured = measured
        """Whether each answer says what it read and wrote, as a server does."""

    async def answer(self, messages: list[Message]) -> ModelResponse:
        if any("Title:" in str(m.content) for m in messages if m.role == "user"):
            return ModelResponse(role="assistant", content="A title")
        self.requests.append([self._sent(m) for m in messages])
        last = messages[-1]
        text = str(last.content)
        if last.role == "user" and "look first" in text:
            return self._call("look-1", "list_scheduled_tasks")
        if last.role == "user" and "ask a helper" in text:
            return self._call("spawn-1", "spawn_agent", task="say hi", agent_name="explorer")
        if last.role == "user" and "deploy" in text:
            return self._call("shell-1", "run_shell_command", command="touch deployed.txt")
        return self._said(f"Answer {len(self.requests)}.")

    def _said(self, text: str) -> ModelResponse:
        return ModelResponse(
            role="assistant",
            content=text,
            response_usage=self._usage(1200, 9),
        )

    def _call(self, call_id: str, name: str, **arguments: Any) -> ModelResponse:
        return ModelResponse(
            role="assistant",
            tool_calls=[
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(arguments)},
                }
            ],
            response_usage=self._usage(1100, 7),
        )

    def _usage(self, read: int, wrote: int) -> MessageMetrics | None:
        if not self.measured:
            return None
        # Each call reads more than the last, as a growing chat does.
        read += 100 * len(self.requests)
        return MessageMetrics(input_tokens=read, output_tokens=wrote, total_tokens=read + wrote)

    @staticmethod
    def _sent(message: Message) -> dict[str, Any]:
        sent = message.to_dict()
        for key in NOT_SENT:
            sent.pop(key, None)
        return sent


Probe = Callable[[Rig], Awaitable[None]]
"""What a play asks the backend after each step, as the app does after each run."""


async def _nothing(rig: Rig) -> None:
    return None


async def play(
    root: Path, recorder: Recorder, patch: pytest.MonkeyPatch, probe: Probe = _nothing
) -> list[Any]:
    """The chat, start to end, over one restart; the top-level runs it stored."""
    nonces = (f"{n:08x}" for n in itertools.count(1))
    patch.setattr(untrusted.secrets, "token_hex", lambda _n: next(nonces))
    patch.setattr(prompt_builder, "datetime", FixedClock)
    patch.setattr(ModelRegistry, "get_model", lambda self, name=None: ScriptedModel(recorder))
    patch.setattr(ModelRegistry, "get_context_window", lambda self, name=None: 200_000)
    rig = await Rig(root).start()
    try:
        for n, text in enumerate(("hello", "look first, then answer", "ask a helper"), 1):
            await rig.send(msg.UserMessage(id=f"m-{n}", text=text))
            await rig.settle()
            await probe(rig)
        await rig.send(msg.UserMessage(id="m-4", text="deploy it"))
        await rig.settle()
        await probe(rig)
        (requirement_id,) = rig.waiting()
        session_id = rig.backend.session_id
    finally:
        await rig.settle()
        await rig.stop()
    after = await Rig(root, resume=session_id).start()
    try:
        await probe(after)
        await after.send(
            msg.HITLResponse(id="h-1", requirement_id=requirement_id, action="confirm")
        )
        await after.settle()
        await probe(after)
        await after.send(msg.UserMessage(id="m-5", text="and now?"))
        await after.settle()
        await probe(after)
        return await after.stored_runs()
    finally:
        await after.settle()
        await after.stop()


def _as_one(requests: list[list[dict[str, Any]]], root: Path) -> str:
    """The requests, the play's own directory and a spawn's wall-clock time named alike in both plays."""
    text = json.dumps(requests, sort_keys=True, default=str)
    for form in (str(root), str(root).replace("/", "-")):
        text = text.replace(form, "<play>")
    return re.sub(r"\[Time: \d+\.\ds\]", "[Time: <elapsed>]", text)


def _prompts(run: Any) -> list[Message]:
    return [m for m in run.messages or [] if m.role == "system"]


async def test_the_model_is_shown_the_same_requests_when_runs_are_stored_slim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    StoredRuns.install()
    with monkeypatch.context() as before:
        before.setattr(StoredRuns, "for_storage", classmethod(lambda cls, run: run))
        old = Recorder()
        old_runs = await play(tmp_path / "before", old, before)
    new = Recorder()
    new_runs = await play(tmp_path / "after", new, monkeypatch)

    shown = [[m["role"] for m in request] for request in new.requests]
    assert ["system", "user"] in shown, "a plain turn"
    assert any(r[-1] == "tool" and len(r) > 3 for r in shown), "a turn after a tool call"
    assert any(r[:2] == ["system", "user"] and len(r) == 2 for r in shown[1:]), "a sub-agent"
    assert len(new.requests) == len(old.requests) >= 8
    assert _as_one(new.requests, tmp_path / "after") == _as_one(old.requests, tmp_path / "before")

    assert [r.status for r in new_runs] == [RunStatus.completed] * 5
    for run in new_runs:
        (prompt,) = _prompts(run)
        assert prompt.content is None, "a finished run keeps no prompt text"
        assert SystemPromptPlaceholder.stored_chars(prompt), "it keeps the prompt's length"
    for run in old_runs:
        (prompt,) = _prompts(run)
        assert prompt.content, "stored as before, every run held the prompt"


def _run(status: RunStatus, **extra: Any) -> RunOutput:
    return RunOutput(
        run_id=f"run-{status.value}",
        agent_id="igni",
        status=status,
        messages=[Message(role="system", content=PROMPT), Message(role="user", content="hi")],
        **extra,
    )


@pytest.mark.parametrize("status", [RunStatus.paused, RunStatus.running, RunStatus.error])
def test_a_run_that_can_still_be_continued_keeps_its_prompt(status: RunStatus) -> None:
    """Agno continues a paused run from the prompt stored with it."""
    run = _run(status)

    assert StoredRuns.for_storage(run) is run


@pytest.mark.parametrize("status", [RunStatus.completed, RunStatus.cancelled])
def test_a_finished_run_keeps_the_prompt_s_length_and_the_caller_s_run_its_text(
    status: RunStatus,
) -> None:
    run = _run(status)

    stored = StoredRuns.for_storage(run)

    (prompt,) = _prompts(stored)
    assert prompt.content is None
    assert SystemPromptPlaceholder.stored_chars(prompt) == len(PROMPT)
    assert prompt.id == run.messages[0].id, "the same message, its text gone"
    assert [m.content for m in stored.messages[1:]] == ["hi"]
    assert run.messages[0].content == PROMPT, "the run the caller holds is untouched"


def test_a_finished_team_run_s_members_are_stored_slim_by_their_own_status() -> None:
    done = _run(RunStatus.completed)
    waiting = _run(RunStatus.paused)
    team = TeamRunOutput(
        run_id="team",
        team_id="igni",
        status=RunStatus.completed,
        messages=[Message(role="system", content=PROMPT)],
        member_responses=[done, waiting],
    )

    stored = StoredRuns.for_storage(team)

    assert _prompts(stored)[0].content is None
    assert _prompts(stored.member_responses[0])[0].content is None
    assert stored.member_responses[1] is waiting
    assert team.member_responses[0] is done and done.messages[0].content == PROMPT
