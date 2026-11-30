"""After a stop, the next message is answered and the session goes idle.

Session ``6fa3e09e`` and the three window specs that stopped a run and then
sent a message: the reply never came. A stopped session had become a session
that swallowed the next message.

The cause was the interrupted-run recap (#86): a run the person stopped is
left out of the history Agno builds — its status is ``cancelled`` or
``paused`` — so the next message was read as if the turn had never happened,
and the recap quoted the stopped request back at the model. The model took
the stopped request up again instead of answering the new message: it hung
on it, or it asked for the approval the person had already refused, and the
new message was never answered.

The stopped turn now stays in the conversation the model is shown — closed
the way an abandoned pause is closed — so the next message is read after it.

Every test runs the orchestrator the app builds over a real backend, with the
real agent, its tools, hooks and approvals and a real database; only the
language model is a script, so what it was shown is what it is asked.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from agno.models.base import Model
from agno.models.message import Message
from agno.models.response import ModelResponse

from igni_core.backend.activity import ActivityState
from igni_core.backend.server import BackendServer
from igni_core.core.config.models import ModelRegistry
from igni_core.core.config.settings_loader import SettingsLoader
from igni_core.protocol import messages as msg
from igni_core.protocol.schemas.envelope import Standing
from tests.host_model_helpers import HostRig

HANG = "hang"
DEPLOY = "deploy"
FAIL = "fail"
NEXT = "Reply with exactly TKN42."


class Shown:
    """One model call: what the model was shown, as ``role: text`` lines."""

    def __init__(self, messages: list[Message]) -> None:
        self.lines = [self._line(m) for m in messages if m.role != "system"]

    @staticmethod
    def _line(message: Message) -> str:
        calls = [c.get("function", {}) for c in message.tool_calls or []]
        called = "".join(f" calls {c.get('name')}({c.get('arguments')})" for c in calls)
        return f"{message.role}: {message.content}{called}"

    def position(self, text: str) -> int:
        """Where ``text`` first shows in the conversation, or -1."""
        return "\n".join(self.lines).find(text)

    def has(self, text: str) -> bool:
        return self.position(text) >= 0


class Brain:
    """The scripted model: it answers from the last message it is shown.

    A message that says ``hang`` never gets an answer, and one that says
    ``deploy`` asks the shell to touch a file — an approval in the default
    mode, so the turn stands paused for a person. Both are read out of the
    message the model is shown, the way the window specs' scripted model
    reads them: a message that carries the stopped turn's words brings the
    stopped turn's behaviour back with it.
    """

    def __init__(self) -> None:
        self.shown: list[Shown] = []
        self.holding = asyncio.Event()
        self.calls = 0

    async def answer(self, messages: list[Message]) -> ModelResponse:
        if any("Title:" in str(m.content) for m in messages if m.role == "user"):
            return ModelResponse(role="assistant", content="Named.")
        self.calls += 1
        self.shown.append(Shown(messages))
        last = messages[-1]
        text = str(last.content) if last.role == "user" else ""
        if HANG in text:
            self.holding.set()
            await asyncio.sleep(3600)
        if FAIL in text:
            raise RuntimeError("the model provider is down")
        if DEPLOY in text:
            return ModelResponse(
                role="assistant",
                tool_calls=[
                    {
                        "id": "shell-1",
                        "type": "function",
                        "function": {
                            "name": "run_shell_command",
                            "arguments": json.dumps({"command": "touch deployed.txt"}),
                        },
                    }
                ],
            )
        return ModelResponse(role="assistant", content="On it.")


class ScriptedModel(Model):
    """A model that answers from :class:`Brain`."""

    def __init__(self, brain: Brain) -> None:
        super().__init__(id="scripted", provider="test")
        self._brain = brain

    async def ainvoke_stream(self, *args: Any, **kwargs: Any) -> AsyncIterator[ModelResponse]:
        yield await self._brain.answer(kwargs["messages"])

    async def ainvoke(self, *args: Any, **kwargs: Any) -> ModelResponse:
        return await self._brain.answer(kwargs["messages"])

    def invoke(self, *args: Any, **kwargs: Any) -> ModelResponse:  # pragma: no cover
        raise NotImplementedError

    def invoke_stream(self, *args: Any, **kwargs: Any) -> Any:  # pragma: no cover
        raise NotImplementedError

    def _parse_provider_response(self, response: Any, **kwargs: Any) -> ModelResponse:
        return response

    def _parse_provider_response_delta(self, response: Any) -> ModelResponse:
        return response


class Rig(HostRig):
    """The app's orchestrator over a real boot backend, its queue the backend's own."""

    def __init__(self, tmp_path: Path) -> None:
        super().__init__(tmp_path)
        self.backend = BackendServer(
            SettingsLoader.load(project_dir=self.project),
            project_dir=self.project,
        )
        self.session = self.backend  # type: ignore[assignment]

    async def start(self, **_: Any) -> Rig:  # type: ignore[override]
        queue = self.backend.message_queue
        assert queue is not None
        self.backend.wire_queue_hook(queue)
        await super().start(queue=queue)
        return self

    def send(self, message: msg.Message) -> asyncio.Task[None]:
        """Sent from igni's window, handled in the background as the serve loop does."""
        message.mark_from("ws-1", Standing.WINDOW)
        assert self.orchestrator is not None
        return self.orchestrator.spawn_dispatch(message)

    def queued_echoes(self) -> list[str]:
        return [
            m.text for m in self.windows.sent if isinstance(m, msg.UserMessageReceived) and m.queued
        ]

    def waiting(self) -> list[str]:
        return [
            r.requirement_id
            for m in self.backend.controllers.hitl.waiting_messages()
            for r in m.requirements
        ]

    def said(self, text: str) -> bool:
        return any(isinstance(m, msg.ContentDelta) and text in m.text for m in self.windows.sent)

    async def settle(self) -> None:
        """Let the tasks the messages started finish."""
        assert self.orchestrator is not None
        pending = self.orchestrator.in_flight.pending()
        if pending:
            await asyncio.wait_for(asyncio.gather(*pending), 30)


@pytest.fixture
def brain(monkeypatch) -> Brain:
    brain = Brain()
    monkeypatch.setattr(ModelRegistry, "get_model", lambda self, name=None: ScriptedModel(brain))
    monkeypatch.setattr(ModelRegistry, "get_context_window", lambda self, name=None: 200_000)
    return brain


@pytest.fixture
async def rig(tmp_path: Path, brain: Brain):
    rig = await Rig(tmp_path).start()
    try:
        yield rig
    finally:
        await rig.settle()
        await rig.stop()


def _asked(brain: Brain, text: str) -> Shown:
    """The one call whose latest message is ``text``."""
    asked = [s for s in brain.shown if s.lines and text in s.lines[-1]]
    assert asked, f"the model was never shown {text!r}"
    return asked[-1]


async def test_the_next_message_after_a_stop_is_answered(rig: Rig, brain: Brain) -> None:
    """A run stopped before it said anything: the next message is a turn of its own."""
    first = rig.send(msg.UserMessage(id="m-1", text=HANG))
    await asyncio.wait_for(brain.holding.wait(), 10)

    await rig.backend.cancel_run()
    await asyncio.wait_for(first, 30)
    await rig.settle()

    assert not rig.backend.turn_in_progress, "the stopped turn is over"
    assert rig.backend.activity().state is ActivityState.IDLE, "the session is idle"

    await asyncio.wait_for(rig.send(msg.UserMessage(id="m-2", text=NEXT)), 30)
    await rig.settle()

    assert rig.queued_echoes() == [], "the message is a turn of its own, not a queued one"
    asked = _asked(brain, NEXT)
    assert asked.has(NEXT), "the model was shown the message"
    assert rig.said("On it."), "the assistant answered"
    assert rig.backend.activity().state is ActivityState.IDLE, "the session is idle again"


async def test_the_stopped_turn_is_not_quoted_back_at_the_model(rig: Rig, brain: Brain) -> None:
    """The stopped request is history, not a request the model takes up again."""
    first = rig.send(msg.UserMessage(id="m-1", text=HANG))
    await asyncio.wait_for(brain.holding.wait(), 10)

    await rig.backend.cancel_run()
    await asyncio.wait_for(first, 30)
    await rig.settle()

    await asyncio.wait_for(rig.send(msg.UserMessage(id="m-2", text=NEXT)), 30)
    await rig.settle()

    asked = _asked(brain, NEXT)
    latest = asked.lines[-1]
    assert HANG not in latest, "the stopped request is not part of the new message"
    assert "interrupted before completion" not in latest, "no recap rides with the message"


async def test_the_stopped_turn_stays_in_what_the_model_is_shown(rig: Rig, brain: Brain) -> None:
    """The turn the person stopped is still in the conversation the model reads."""
    first = rig.send(msg.UserMessage(id="m-1", text=HANG))
    await asyncio.wait_for(brain.holding.wait(), 10)

    await rig.backend.cancel_run()
    await asyncio.wait_for(first, 30)
    await rig.settle()

    await asyncio.wait_for(rig.send(msg.UserMessage(id="m-2", text=NEXT)), 30)
    await rig.settle()

    asked = _asked(brain, NEXT)
    assert asked.has(HANG), "the stopped turn is still there"
    assert asked.position(HANG) < asked.position(NEXT), "and it comes before the new message"


async def test_the_next_message_after_a_stop_ends_a_paused_turn_is_answered(
    rig: Rig, brain: Brain
) -> None:
    """A run stopped while an approval waited: the next message is a turn of its own."""
    rig.send(msg.UserMessage(id="m-1", text=DEPLOY))
    for _ in range(500):
        if rig.waiting():
            break
        await asyncio.sleep(0.01)
    assert rig.waiting(), "the turn paused on an approval"

    await rig.backend.cancel_run()
    await rig.settle()

    assert rig.waiting() == [], "the approval is gone"
    assert not rig.backend.turn_in_progress, "the stopped turn is over"
    assert rig.backend.activity().state is ActivityState.IDLE, "the session is idle"

    await asyncio.wait_for(rig.send(msg.UserMessage(id="m-2", text=NEXT)), 30)
    await rig.settle()

    assert rig.queued_echoes() == [], "the message is a turn of its own, not a queued one"
    asked = _asked(brain, NEXT)
    assert DEPLOY not in asked.lines[-1], "the stopped request is not part of the new message"
    assert rig.said("On it."), "the assistant answered"
    assert rig.backend.activity().state is ActivityState.IDLE, "the session is idle again"


async def test_the_next_message_after_a_failed_turn_is_answered(rig: Rig, brain: Brain) -> None:
    """A turn whose model call failed: the next message is a turn of its own."""
    await asyncio.wait_for(rig.send(msg.UserMessage(id="m-1", text=FAIL)), 30)
    await rig.settle()

    assert not rig.backend.turn_in_progress, "the failed turn is over"
    assert rig.backend.activity().state is ActivityState.IDLE, "the session is idle"

    await asyncio.wait_for(rig.send(msg.UserMessage(id="m-2", text=NEXT)), 30)
    await rig.settle()

    asked = _asked(brain, NEXT)
    assert FAIL not in asked.lines[-1], "the failed request is not part of the new message"
    assert rig.said("On it."), "the assistant answered"
    assert rig.backend.activity().state is ActivityState.IDLE, "the session is idle again"
