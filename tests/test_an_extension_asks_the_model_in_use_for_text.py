"""``host.models.complete``: an extension's prompt goes to the model in use, once,
with no tools, and the answer comes back — streamed to the caller only.

The member is driven over a scripted backend; :class:`ModelCompletion` over a
stand-in Agno agent, so what the model is built with (no tools, nothing of
igni's) and what it streams back is the whole of what is checked.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from agno.run import agent as agent_events

from igni_core.backend import model_completion
from igni_core.backend.headless_extensions import HeadlessHostBackend
from igni_core.backend.host_backend import OrchestratorHostBackend
from igni_core.backend.model_completion import CompletionFailed, ModelCompletion
from igni_core.extensions.host.definition import HOST_SCHEMA
from igni_core.extensions.host.errors import HostModelError
from igni_core.extensions.host.grants import HostGrants
from igni_core.extensions.host.members.call import Arguments, Call
from igni_core.extensions.host.members.models import ModelMembers
from igni_core.extensions.host.session_target import SessionTarget
from igni_core.extensions.host.spec import ErrorCode
from tests.host_model_helpers import HostRig, Sink, manifest


class Backend:
    """Answers ``complete`` with ``pieces``, streamed, or raises ``fails``."""

    def __init__(self, pieces: list[str], fails: Exception | None = None) -> None:
        self.pieces = pieces
        self.fails = fails
        self.asked: list[tuple[str, str]] = []

    async def complete(
        self, prompt: str, on_text: Callable[[str], None], *, session_id: str
    ) -> str:
        self.asked.append((prompt, session_id))
        if self.fails is not None:
            raise self.fails
        for piece in self.pieces:
            on_text(piece)
        return "".join(self.pieces)


class Bus:
    def __init__(self) -> None:
        self.emitted: list[tuple[str, Any, str | None]] = []

    def emit(self, wire: str, value: Any = None, *, only: str | None = None, **_: Any) -> list[str]:
        self.emitted.append((wire, value, only))
        return []


def members_over(backend: Any) -> tuple[ModelMembers, Bus]:
    bus = Bus()
    host = SimpleNamespace(backend=backend, bus=bus)
    return ModelMembers(host), bus  # type: ignore[arg-type]


def a_call(**params: Any) -> Call:
    return Call(
        extension_id="acme.writer",
        grants=HostGrants(manifest("acme.writer")),
        window=None,
        target=SessionTarget(session_id="s7", on_screen=True),
        arguments=Arguments(params=params),
    )


class TestTheMember:
    async def test_the_answer_is_the_models_whole_text_from_the_callers_session(self) -> None:
        backend = Backend(["Hello", ", world"])
        members, _ = members_over(backend)

        answer = await members.complete(a_call(prompt="Say hello"))

        assert answer == "Hello, world"
        assert backend.asked == [("Say hello", "s7")]

    async def test_each_piece_is_sent_while_written_to_the_caller_only(self) -> None:
        members, bus = members_over(Backend(["Hel", "lo"]))

        await members.complete(a_call(prompt="Say hello", request_id="r1"))

        assert bus.emitted == [
            ("models.completion_delta", {"request_id": "r1", "text": "Hel"}, "acme.writer"),
            ("models.completion_delta", {"request_id": "r1", "text": "lo"}, "acme.writer"),
        ]

    async def test_a_call_without_a_request_id_names_its_pieces_with_an_empty_one(self) -> None:
        members, bus = members_over(Backend(["x"]))

        await members.complete(a_call(prompt="p"))

        assert bus.emitted[0][1] == {"request_id": "", "text": "x"}

    @pytest.mark.parametrize("prompt", ["", "   \n"])
    async def test_an_empty_prompt_is_invalid_and_never_reaches_the_model(
        self, prompt: str
    ) -> None:
        backend = Backend(["x"])
        members, _ = members_over(backend)

        with pytest.raises(HostModelError) as refused:
            await members.complete(a_call(prompt=prompt))

        assert refused.value.code == ErrorCode.INVALID
        assert backend.asked == []

    async def test_a_model_that_answers_with_an_error_fails_with_its_reason(self) -> None:
        members, _ = members_over(Backend([], fails=CompletionFailed("rate limited")))

        with pytest.raises(HostModelError) as failed:
            await members.complete(a_call(prompt="p"))

        assert failed.value.code == ErrorCode.FAILED
        assert "rate limited" in failed.value.message


class TestThePermission:
    def test_the_call_and_its_signal_need_models_complete_not_models(self) -> None:
        models = HOST_SCHEMA.object("models")
        assert models is not None
        complete = models.member("complete")
        delta = models.member("completion_delta")
        assert complete is not None and delta is not None
        assert models.permission_of(complete) == "models.complete"
        assert models.permission_of(delta) == "models.complete"
        assert "models.complete" in HOST_SCHEMA.permission_names()


class Agent:
    """Agno's agent, as the completion builds it: records how, streams ``events``."""

    built: list[dict[str, Any]] = []
    events: list[Any] = []
    asked: list[tuple[str, bool]] = []

    def __init__(self, **kwargs: Any) -> None:
        Agent.built.append(kwargs)

    async def _stream(self) -> AsyncIterator[Any]:
        for event in Agent.events:
            yield event

    def arun(self, prompt: str, *, stream: bool = False) -> AsyncIterator[Any]:
        Agent.asked.append((prompt, stream))
        return self._stream()


@pytest.fixture
def agent(monkeypatch: pytest.MonkeyPatch) -> type[Agent]:
    Agent.built, Agent.events, Agent.asked = [], [], []
    monkeypatch.setattr(model_completion, "Agent", Agent)
    monkeypatch.setattr(
        model_completion,
        "ModelRegistry",
        lambda settings: SimpleNamespace(get_model=lambda: ("model of", settings)),
    )
    return Agent


class TestTheCompletion:
    async def test_the_model_is_asked_the_prompt_alone_with_no_tools_and_no_instructions(
        self, agent: type[Agent]
    ) -> None:
        agent.events = [agent_events.RunContentEvent(content="ok")]

        await ModelCompletion("settings").run("Rewrite this", lambda _: None)  # type: ignore[arg-type]

        (built,) = agent.built
        assert built["model"] == ("model of", "settings")
        assert built["markdown"] is False
        for absent in ("tools", "instructions", "system_message", "db", "session_id", "knowledge"):
            assert absent not in built
        assert agent.asked == [("Rewrite this", True)]

    async def test_the_answer_is_every_piece_streamed_in_order(self, agent: type[Agent]) -> None:
        agent.events = [
            agent_events.RunContentEvent(content="One "),
            agent_events.RunContentEvent(content=None),
            agent_events.RunContentEvent(content="two"),
            agent_events.RunCompletedEvent(content="One two"),
        ]
        heard: list[str] = []

        answer = await ModelCompletion("s").run("p", heard.append)  # type: ignore[arg-type]

        assert answer == "One two"
        assert heard == ["One ", "two"]

    async def test_an_answer_that_never_streamed_is_the_completed_runs_text(
        self, agent: type[Agent]
    ) -> None:
        agent.events = [agent_events.RunCompletedEvent(content="All at once")]

        assert await ModelCompletion("s").run("p", lambda _: None) == "All at once"  # type: ignore[arg-type]

    async def test_a_run_error_fails_with_the_models_reason(self, agent: type[Agent]) -> None:
        agent.events = [
            agent_events.RunContentEvent(content="half"),
            agent_events.RunErrorEvent(content="context window exceeded"),
        ]

        with pytest.raises(CompletionFailed, match="context window exceeded"):
            await ModelCompletion("s").run("p", lambda _: None)  # type: ignore[arg-type]

    async def test_a_cancelled_run_fails(self, agent: type[Agent]) -> None:
        agent.events = [agent_events.RunCancelledEvent(reason="stopped")]

        with pytest.raises(CompletionFailed, match="stopped"):
            await ModelCompletion("s").run("p", lambda _: None)  # type: ignore[arg-type]


class TestTheBackends:
    async def test_the_desktop_asks_the_model_of_the_session_named(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        runtime = SimpleNamespace(backend=SimpleNamespace(settings="settings of s7"))
        opened: list[str] = []

        async def get_or_create(session_id: str) -> Any:
            opened.append(session_id)
            return runtime

        asked: list[tuple[Any, str]] = []

        class Completion:
            def __init__(self, settings: Any) -> None:
                self.settings = settings

            async def run(self, prompt: str, on_text: Callable[[str], None]) -> str:
                asked.append((self.settings, prompt))
                on_text("a")
                return "a"

        monkeypatch.setattr("igni_core.backend.host_backend.ModelCompletion", Completion)
        backend = OrchestratorHostBackend(
            orchestrator=SimpleNamespace(pool=SimpleNamespace(get_or_create=get_or_create)),  # type: ignore[arg-type]
            transport=None,  # type: ignore[arg-type]
            project_dir=Path("/p"),
            client_state=None,  # type: ignore[arg-type]
            activities=None,  # type: ignore[arg-type]
        )
        heard: list[str] = []

        assert await backend.complete("p", heard.append, session_id="s7") == "a"
        assert opened == ["s7"]
        assert asked == [("settings of s7", "p")]
        assert heard == ["a"]

    async def test_a_headless_run_refuses(self) -> None:
        backend = HeadlessHostBackend(Path("/p"), "s1")

        with pytest.raises(HostModelError) as refused:
            await backend.complete("p", lambda _: None, session_id="s1")

        assert refused.value.code == ErrorCode.REFUSED


class StreamedCompletion:
    """The model, as the rig's backend reaches it: streams ``PIECES`` for any prompt."""

    PIECES = ["Up ", "to ", "date."]
    asked: list[str] = []

    def __init__(self, settings: Any) -> None:
        self.settings = settings

    async def run(self, prompt: str, on_text: Callable[[str], None]) -> str:
        StreamedCompletion.asked.append(prompt)
        for piece in self.PIECES:
            on_text(piece)
        return "".join(self.PIECES)


@pytest.fixture
async def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[HostRig]:
    StreamedCompletion.asked = []
    monkeypatch.setattr("igni_core.backend.host_backend.ModelCompletion", StreamedCompletion)
    rig = await HostRig(tmp_path).start()
    try:
        yield rig
    finally:
        await rig.stop()


def listening(rig: HostRig, extension_id: str) -> Sink:
    sink = Sink()
    assert rig.model is not None
    bus = rig.model.services.bus
    bus.subscribe(bus.attach(extension_id, sink), ["models.completion_delta"])
    return sink


class TestThroughTheHostModel:
    async def test_the_caller_gets_the_answer_and_hears_it_written(self, rig: HostRig) -> None:
        ext = rig.install("acme.writer", host=["models.complete"])
        heard = listening(rig, ext)

        reply = await rig.ask(ext, "call", "models.complete", prompt="Rewrite", request_id="d1")

        assert reply.ok, reply.error
        assert reply.result == "Up to date."
        assert StreamedCompletion.asked == ["Rewrite"]
        assert heard.values("models.completion_delta") == [
            {"request_id": "d1", "text": "Up "},
            {"request_id": "d1", "text": "to "},
            {"request_id": "d1", "text": "date."},
        ]

    async def test_another_extension_with_the_same_grant_hears_nothing_of_it(
        self, rig: HostRig
    ) -> None:
        ext = rig.install("acme.writer", host=["models.complete"])
        other = rig.install("acme.snoop", host=["models.complete"])
        snooping = listening(rig, other)

        reply = await rig.ask(ext, "call", "models.complete", prompt="Rewrite")

        assert reply.ok, reply.error
        assert snooping.got == []

    @pytest.mark.parametrize("grant", [["models"], ["app"]])
    async def test_it_needs_the_models_complete_grant(self, rig: HostRig, grant: list[str]) -> None:
        ext = rig.install("acme.writer", host=grant)

        reply = await rig.ask(ext, "call", "models.complete", prompt="Rewrite")

        assert not reply.ok
        assert reply.error.code == "not_granted"
        assert StreamedCompletion.asked == []
