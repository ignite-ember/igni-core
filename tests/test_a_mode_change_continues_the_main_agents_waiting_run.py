"""Switching to Auto continues the main agent's run that waits on an approval.

A mode change already released the sub-agents' waiting requests
(``tests/test_a_mode_change_releases_the_approvals_it_now_allows.py``),
but the main agent's own paused run kept its dialog: the new mode was
only read for the next call. Now a switch settles the main agent's
waiting approvals the same way: a run whose every waiting call the new
mode allows is continued as the person's answer would continue it, and
every window is told the request is resolved; what the mode would still
ask about or refuses stays for the person.

The orchestrator the app builds, over a real backend whose main agent is
a real Agno agent with a scripted model, pausing on a tool that needs
confirmation.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from agno.agent import Agent
from agno.db.sqlite import AsyncSqliteDb
from agno.models.base import Model
from agno.models.message import Message
from agno.models.response import ModelResponse
from agno.tools import tool

from igni_core.backend.server import BackendServer
from igni_core.core.config.settings_loader import SettingsLoader
from igni_core.protocol import messages as msg
from igni_core.protocol.schemas.envelope import Standing
from tests.host_model_helpers import HostRig


class ScriptedModel(Model):
    """Calls each tool it is given in turn, once, then says what they returned."""

    def __init__(self, calls: list[tuple[str, dict[str, Any]]]) -> None:
        super().__init__(id="scripted", provider="test")
        self._calls = calls

    def _answer(self, messages: list[Message]) -> ModelResponse:
        results = [str(m.content) for m in messages if m.role == "tool"]
        if not results:
            response = ModelResponse(
                tool_calls=[
                    {
                        "id": f"call-{name}",
                        "type": "function",
                        "function": {"name": name, "arguments": json.dumps(args)},
                    }
                    for name, args in self._calls
                ]
            )
        else:
            response = ModelResponse(content="Done: " + "; ".join(results))
        response.role = "assistant"
        return response

    async def ainvoke_stream(self, *args: Any, **kwargs: Any) -> AsyncIterator[ModelResponse]:
        yield self._answer(kwargs["messages"])

    async def ainvoke(self, *args: Any, **kwargs: Any) -> ModelResponse:
        return self._answer(kwargs["messages"])

    def invoke(self, *args: Any, **kwargs: Any) -> ModelResponse:  # pragma: no cover
        raise NotImplementedError

    def invoke_stream(self, *args: Any, **kwargs: Any) -> Any:  # pragma: no cover
        raise NotImplementedError

    def _parse_provider_response(self, response: Any, **kwargs: Any) -> ModelResponse:
        return response

    def _parse_provider_response_delta(self, response: Any) -> ModelResponse:
        return response


class Side:
    """What the tools did."""

    def __init__(self) -> None:
        self.calls: list[str] = []


def _tools(side: Side) -> list[Any]:
    @tool(requires_confirmation=True)
    def deploy(target: str) -> str:
        """Deploy to a target."""
        side.calls.append(f"deploy {target}")
        return f"deployed {target}"

    @tool(requires_confirmation=True)
    def save_file(path: str, content: str) -> str:
        """Write a file."""
        side.calls.append(f"write {path}")
        return f"wrote {path}"

    @tool(requires_user_input=True, user_input_fields=["target"])
    def choose_target(target: str) -> str:
        """Ask the person which target to use."""
        side.calls.append(f"chose {target}")
        return f"chose {target}"

    return [deploy, save_file, choose_target]


class _Rig(HostRig):
    """The app's orchestrator over a real backend whose main agent is a real Agno agent."""

    def __init__(self, tmp_path: Path, calls: list[tuple[str, dict[str, Any]]]) -> None:
        super().__init__(tmp_path)
        self.side = Side()
        backend = BackendServer(
            SettingsLoader.load(project_dir=self.project), project_dir=self.project
        )
        backend._session.main_team = Agent(  # type: ignore[assignment]
            name="igni",
            model=ScriptedModel(calls),
            tools=_tools(self.side),
            db=AsyncSqliteDb(db_file=str(tmp_path / "agno.db"), session_table="ember_sessions"),
            session_id=backend.session_id,
        )
        self.backend = backend
        self.session = backend  # type: ignore[assignment]

    def waiting(self) -> list[str]:
        return [
            r.requirement_id
            for m in self.backend.controllers.hitl.waiting_messages()
            for r in m.requirements
        ]

    async def ask(self, text: str) -> None:
        message = msg.UserMessage(id="m-1", text=text)
        message.mark_from("ws-1", Standing.WINDOW)
        assert self.orchestrator is not None
        await self.orchestrator.dispatch(message)
        await self.settle()

    async def until(self, done: Any) -> None:
        for _ in range(300):
            if done():
                return
            await asyncio.sleep(0.01)
        raise AssertionError("it never happened")

    def resolved(self) -> list[str]:
        return [m.requirement_id for m in self.windows.of(msg.RequirementResolved)]


@pytest.fixture
async def paused(tmp_path: Path, request: pytest.FixtureRequest):
    """A rig whose main agent's run is paused on the calls the test names."""
    calls = getattr(request, "param", [("deploy", {"target": "prod"})])
    rig = await _Rig(tmp_path, calls).start()
    await rig.ask("ship it")
    assert len(rig.waiting()) == len(calls), "the main agent's run waits on the person"
    try:
        yield rig
    finally:
        await rig.stop()


async def test_switching_to_auto_continues_the_main_agents_run(paused: _Rig) -> None:
    asked = paused.waiting()
    ended_before = len(paused.windows.of(msg.StreamEnd))

    switch = paused.backend._session.mode.set_permission_mode("bypassPermissions")

    assert switch.changed
    await paused.until(lambda: len(paused.windows.of(msg.StreamEnd)) > ended_before)
    assert paused.side.calls == ["deploy prod"], "the waiting call ran"
    assert paused.waiting() == []
    assert paused.resolved() == asked, "every window closes the dialog"
    replies = "".join(m.text for m in paused.windows.of(msg.ContentDelta))
    assert "Done: deployed prod" in replies, "the run went on to its reply"


async def test_a_mode_that_would_still_ask_leaves_the_run_waiting(paused: _Rig) -> None:
    asked = paused.waiting()

    # Accept-edits allows file edits, not a deploy.
    paused.backend._session.mode.set_permission_mode("acceptEdits")

    await asyncio.sleep(0.1)
    assert paused.side.calls == []
    assert paused.waiting() == asked
    assert paused.resolved() == []


async def test_a_mode_that_refuses_the_call_still_only_releases(paused: _Rig) -> None:
    asked = paused.waiting()

    paused.backend._session.mode.set_permission_mode("dontAsk")

    await asyncio.sleep(0.1)
    assert paused.side.calls == [], "a mode change never rejects"
    assert paused.waiting() == asked
    assert paused.resolved() == []


@pytest.mark.parametrize(
    "paused",
    [[("save_file", {"path": "notes.md", "content": "x"}), ("deploy", {"target": "prod"})]],
    indirect=True,
)
async def test_what_the_mode_allows_waits_confirmed_beside_what_it_does_not(
    paused: _Rig,
) -> None:
    ids = {
        r.tool_name: r.requirement_id
        for m in paused.backend.controllers.hitl.waiting_messages()
        for r in m.requirements
    }

    paused.backend._session.mode.set_permission_mode("acceptEdits")

    await paused.until(lambda: paused.resolved() == [ids["save_file"]])
    assert paused.side.calls == [], "the run cannot go on while the deploy waits"
    assert paused.waiting() == [ids["deploy"]]

    # The person answers the deploy: the edit the mode allowed runs with it.
    answer = msg.HITLResponse(id="a-1", requirement_id=ids["deploy"], action="confirm")
    answer.mark_from("ws-1", Standing.WINDOW)
    assert paused.orchestrator is not None
    await paused.orchestrator.dispatch(answer)
    await paused.until(lambda: len(paused.side.calls) == 2)
    assert sorted(paused.side.calls) == ["deploy prod", "write notes.md"]


@pytest.mark.parametrize(
    "paused",
    [[("save_file", {"path": "notes.md", "content": "x"}), ("deploy", {"target": "prod"})]],
    indirect=True,
)
async def test_an_answer_that_switches_mode_is_the_runs_only_continuation(paused: _Rig) -> None:
    ids = {
        r.tool_name: r.requirement_id
        for m in paused.backend.controllers.hitl.waiting_messages()
        for r in m.requirements
    }
    continued: list[str] = []
    team = paused.backend._session.main_team
    original = team.acontinue_run

    def counting(*args: Any, **kwargs: Any) -> Any:
        continued.append(kwargs.get("run_id", ""))
        return original(*args, **kwargs)

    team.acontinue_run = counting  # type: ignore[method-assign]
    answer = msg.HITLResponseBatch(
        id="a-1",
        decisions=[
            msg.HITLDecision(
                requirement_id=ids["deploy"],
                action="confirm",
                set_permission_mode="bypassPermissions",
            )
        ],
    )
    answer.mark_from("ws-1", Standing.WINDOW)
    assert paused.orchestrator is not None

    await paused.orchestrator.dispatch(answer)
    await paused.settle()
    await asyncio.sleep(0.2)

    assert len(continued) == 1, "the answer continues the run; the mode change does not again"


@pytest.mark.parametrize("paused", [[("choose_target", {"target": ""})]], indirect=True)
async def test_a_question_for_the_persons_input_is_not_released(paused: _Rig) -> None:
    asked = paused.waiting()

    paused.backend._session.mode.set_permission_mode("bypassPermissions")

    await asyncio.sleep(0.1)
    assert paused.side.calls == []
    assert paused.waiting() == asked
    assert paused.resolved() == []
