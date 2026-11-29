"""A turn that will not end on its own: igni stops it at one of its limits.

Nothing bounded a plain agent turn: a model that kept calling tools
kept calling them, and the ``models.max_run_timeout`` the settings
carried was never read by anything. The ``limits`` block bounds a turn
four ways — its tool calls, its wall clock, its tokens and a repeated
call — and every one of them ends the turn the same way: the model is
told, and may answer once more in that same turn.

Every test runs a real backend over a real agent, its tools, its hooks
and a real database; only the language model is a script, so what it
was shown is what it is asked.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from agno.metrics import MessageMetrics
from agno.models.base import Model
from agno.models.message import Message
from agno.models.response import ModelResponse

from igni_core.backend.activity import ActivityState
from igni_core.backend.server import BackendServer
from igni_core.core.config.models import ModelRegistry
from igni_core.core.config.schemas.limits import LimitsConfig
from igni_core.core.config.settings_loader import SettingsLoader
from igni_core.core.limits.limit_reason import LimitReason
from igni_core.core.limits.turn_budget import TurnBudget
from igni_core.protocol import messages as msg
from igni_core.protocol.schemas.envelope import Standing
from tests.host_model_helpers import HostRig

#: The line the model is shown when a turn reaches one of its limits.
#: The second line of every stop.
ANSWER_NOW = "Answer now, in this message only."
#: The line the model is shown for each limit, as the owner approved it.
STOPPED_CALLS = "Stopped: this turn reached its limit of {n} tool calls.\n" + ANSWER_NOW
STOPPED_TIME = "Stopped: this turn reached its time limit of {s} seconds.\n" + ANSWER_NOW
STOPPED_TOKENS = "Stopped: this turn reached its limit of {t} tokens.\n" + ANSWER_NOW
STOPPED_LOOP = "Stopped: this turn repeated the same call to {tool}.\n" + ANSWER_NOW
#: What the model answers once it has been told.
ANSWER = "Here is the answer."


class Shown:
    """One model call: what the model was shown, as ``role: text`` lines."""

    def __init__(self, messages: list[Message]) -> None:
        self.lines = [self._line(m) for m in messages if m.role != "system"]

    @staticmethod
    def _line(message: Message) -> str:
        calls = [c.get("function", {}) for c in message.tool_calls or []]
        called = "".join(f" calls {c.get('name')}({c.get('arguments')})" for c in calls)
        return f"{message.role}: {message.content}{called}"

    def has(self, text: str) -> bool:
        """Whether the model was shown ``text``."""
        return text in "\n".join(self.lines)


class Brain:
    """The scripted model: what to answer, from the conversation so far.

    A tool result that carries the stopped line is answered; any other
    tool result is answered with another call, each with arguments of
    its own so a repeated call is never what stops the turn.
    """

    #: The task the main agent hands to its sub-agent.
    TASK = "TASK-MARKER"

    def __init__(self) -> None:
        self.shown: list[Shown] = []
        self.calls = 0
        self.tool_calls = 0
        #: Whether the model hangs instead of answering.
        self.hang = False
        #: Whether every call is the same call — what the loop detector looks for.
        self.same_call = False
        #: Whether the main agent hands the work to a sub-agent.
        self.spawn = False
        #: Whether the model insists on another call after being told to stop.
        self.insist = False
        #: How many calls the model makes before it answers on its own.
        self.calls_before_answer = 100
        #: What every model call costs, in tokens; ``0`` reports no usage.
        self.tokens_per_call = 0
        #: Where the shell calls of the turn leave their mark.
        self.marker = Path(".")

    async def answer(self, messages: list[Message]) -> ModelResponse:
        self.calls += 1
        self.shown.append(Shown(messages))
        if self.hang:
            await asyncio.Event().wait()
        last = messages[-1]
        if last.role == "tool":
            if str(last.content).startswith("Stopped:") and not self.insist:
                return self._reply(ANSWER)
            if last.tool_call_id == "spawn-1":
                # The spawn came back: the main agent has its answer.
                return self._reply(ANSWER)
        if self.tool_calls >= self.calls_before_answer:
            return self._reply(ANSWER)
        if last.role != "tool" and self.spawn and not self._is_sub_agent(messages):
            return self._spawn()
        self.tool_calls += 1
        return _call(
            f"shell-{self.tool_calls}",
            "run_shell_command",
            command=self._command(),
            tokens=self.tokens_per_call,
        )

    def _is_sub_agent(self, messages: list[Message]) -> bool:
        """Whether this conversation is the sub-agent's, not the main agent's."""
        return any(m.role == "user" and self.TASK in str(m.content) for m in messages)

    def _reply(self, text: str) -> ModelResponse:
        """An answer, with what it cost."""
        return ModelResponse(
            role="assistant",
            content=text,
            response_usage=self._usage(),
        )

    def _spawn(self) -> ModelResponse:
        """The main agent hands the work to a sub-agent."""
        return _call(
            "spawn-1",
            "spawn_agent",
            task=self.TASK,
            agent_name="editor",
            tokens=self.tokens_per_call,
        )

    def _usage(self) -> MessageMetrics | None:
        """What the call cost, when the model reports a usage."""
        if not self.tokens_per_call:
            return None
        return MessageMetrics(input_tokens=self.tokens_per_call, output_tokens=0)

    def _command(self) -> str:
        """The command of the next call: the same one, or one of its own."""
        if self.same_call:
            return f"touch {self.marker}/same.txt"
        return f"touch {self.marker}/{self.tool_calls}.txt"


def _call(call_id: str, name: str, tokens: int = 0, **arguments: Any) -> ModelResponse:
    usage = MessageMetrics(input_tokens=tokens, output_tokens=0) if tokens else None
    return ModelResponse(
        role="assistant",
        tool_calls=[
            {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }
        ],
        response_usage=usage,
    )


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

    def __init__(self, tmp_path: Path, **limits: Any) -> None:
        super().__init__(tmp_path)
        self.marker = self.project / "made"
        self.marker.mkdir(parents=True, exist_ok=True)
        _write_limits(self.project, **limits)
        settings = SettingsLoader.load(project_dir=self.project)
        # The shell runs without asking: the turn under test is about the
        # limits, not about approvals.
        settings.permissions.allow = ["Bash(*)"]
        self.backend = BackendServer(settings, project_dir=self.project)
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

    def reply(self) -> str:
        """What the person was told the model answered."""
        return "".join(m.text for m in self.windows.of(msg.ContentDelta))

    def notices(self) -> list[str]:
        """The informational messages the turn ended with."""
        return [m.text for m in self.windows.of(msg.Info)]

    async def settle(self) -> None:
        """Let the tasks the messages started finish."""
        assert self.orchestrator is not None
        pending = self.orchestrator.in_flight.pending()
        if pending:
            await asyncio.wait_for(asyncio.gather(*pending), 30)


def _write_limits(project: Path, **limits: Any) -> None:
    """Write the project's config: the limits of the turn."""
    if not limits:
        return
    config = project / ".igni" / "config.yaml"
    config.parent.mkdir(parents=True, exist_ok=True)
    lines = ["limits:"]
    for key, value in limits.items():
        lines.append(f"  {key}: {str(value).lower() if isinstance(value, bool) else value}")
    config.write_text("\n".join(lines) + "\n")


@pytest.fixture
def brain(monkeypatch) -> Brain:
    brain = Brain()
    monkeypatch.setattr(ModelRegistry, "get_model", lambda self, name=None: ScriptedModel(brain))
    monkeypatch.setattr(ModelRegistry, "get_context_window", lambda self, name=None: 200_000)
    return brain


async def _rig(tmp_path: Path, brain: Brain, **limits: Any) -> Rig:
    rig = Rig(tmp_path, **limits)
    brain.marker = rig.marker
    await rig.start()
    return rig


# ── The tool-call budget ────────────────────────────────────────


async def test_a_turn_stops_at_its_tool_call_limit_and_the_model_answers(
    tmp_path: Path, brain: Brain
) -> None:
    """The call that crosses the line does not run; the model answers in the same turn."""
    rig = await _rig(tmp_path, brain, max_tool_calls=3)
    try:
        await rig.send(msg.UserMessage(id="m-1", text="keep going"))
        await rig.settle()

        made = sorted(p.name for p in rig.marker.iterdir())
        assert made == ["1.txt", "2.txt", "3.txt"], "the call that crossed the line did not run"
        assert brain.shown[-1].has(STOPPED_CALLS.format(n=3)), brain.shown[-1].lines
        assert ANSWER in rig.reply(), rig.reply()
        assert rig.backend.activity().state is ActivityState.IDLE
        assert rig.notices() == ["This turn made 3 tool calls and was stopped."], rig.notices()
    finally:
        await rig.settle()
        await rig.stop()


async def test_the_model_is_shown_the_line_and_nothing_else(tmp_path: Path, brain: Brain) -> None:
    """The model reads the approved line, verbatim, as the refused call's result."""
    rig = await _rig(tmp_path, brain, max_tool_calls=1)
    try:
        await rig.send(msg.UserMessage(id="m-1", text="keep going"))
        await rig.settle()

        stopped = STOPPED_CALLS.format(n=1)
        results = [
            line for shown in brain.shown for line in shown.lines if line.startswith("tool: ")
        ]
        assert results[-1] == f"tool: {stopped}", results
        assert [r for r in results if r.startswith("tool: Stopped:")] == [f"tool: {stopped}"]
    finally:
        await rig.settle()
        await rig.stop()


# ── The wall clock ───────────────────────────────────────────────


async def test_the_wall_clock_ends_a_hanging_turn(tmp_path: Path, brain: Brain) -> None:
    """A model that never answers does not keep the turn for ever."""
    brain.hang = True
    rig = await _rig(tmp_path, brain, max_turn_seconds=1)
    try:
        await rig.send(msg.UserMessage(id="m-1", text="keep going"))
        await rig.settle()

        assert rig.notices() == ["This turn ran for 1s and was stopped."], rig.notices()
        assert rig.backend.activity().state is ActivityState.IDLE
    finally:
        await rig.settle()
        await rig.stop()


# ── The loop detector ────────────────────────────────────────────


async def test_the_loop_detector_stops_an_identical_repeat(tmp_path: Path, brain: Brain) -> None:
    """The same call with the same arguments, twice: the turn stops there."""
    brain.same_call = True
    rig = await _rig(tmp_path, brain, max_tool_calls=40)
    try:
        await rig.send(msg.UserMessage(id="m-1", text="keep going"))
        await rig.settle()

        assert brain.shown[-1].has(STOPPED_LOOP.format(tool="run_shell_command")), brain.shown[
            -1
        ].lines
        assert ANSWER in rig.reply(), rig.reply()
        assert rig.notices() == ["This turn repeated the same tool call and was stopped."], (
            rig.notices()
        )
    finally:
        await rig.settle()
        await rig.stop()


async def test_a_repeat_with_different_arguments_does_not_stop_the_turn(
    tmp_path: Path, brain: Brain
) -> None:
    """Grepping two different files is not a loop."""
    brain.calls_before_answer = 3
    rig = await _rig(tmp_path, brain, max_tool_calls=40)
    try:
        await rig.send(msg.UserMessage(id="m-1", text="keep going"))
        await rig.settle()

        assert len(list(rig.marker.iterdir())) == 3, "three calls ran; the turn ended on its own"
        assert rig.notices() == [], rig.notices()
    finally:
        await rig.settle()
        await rig.stop()


# ── The token ceiling ────────────────────────────────────────────


async def test_the_token_ceiling_stops_the_turn(tmp_path: Path, brain: Brain) -> None:
    """A turn that costs more than the ceiling is stopped at the call that crosses it."""
    brain.tokens_per_call = 1000
    rig = await _rig(tmp_path, brain, max_turn_tokens=1000)
    try:
        await rig.send(msg.UserMessage(id="m-1", text="keep going"))
        await rig.settle()

        assert list(rig.marker.iterdir()) == [], "the call that crossed the ceiling did not run"
        assert brain.shown[-1].has(STOPPED_TOKENS.format(t="1,000")), brain.shown[-1].lines
        # The turn cost the ceiling and the answer after it: 200 tokens.
        assert rig.notices() == ["This turn used 2,000 tokens and was stopped."], rig.notices()
    finally:
        await rig.settle()
        await rig.stop()


# ── One budget for the main agent and its sub-agents ────────────


async def test_a_sub_agents_calls_count_against_the_same_budget(
    tmp_path: Path, brain: Brain
) -> None:
    """The main agent's calls and its sub-agent's are one turn's calls."""
    brain.spawn = True
    rig = await _rig(tmp_path, brain, max_tool_calls=2)
    try:
        await rig.send(msg.UserMessage(id="m-1", text="hand this over"))
        await rig.settle()

        # The main agent's spawn and the sub-agent's first call ran; the
        # sub-agent's second call crossed the line.
        assert len(list(rig.marker.iterdir())) == 1, sorted(p.name for p in rig.marker.iterdir())
        assert any(shown.has(STOPPED_CALLS.format(n=2)) for shown in brain.shown), [
            shown.lines for shown in brain.shown
        ]
        assert rig.notices() == ["This turn made 2 tool calls and was stopped."], rig.notices()
    finally:
        await rig.settle()
        await rig.stop()


# ── The wall clock, at the call ───────────────────────────────────


async def test_a_turn_past_its_clock_is_told_at_its_next_call() -> None:
    """The wall clock is checked before a call, not only around the run."""
    now = [0.0]
    budget = TurnBudget(LimitsConfig(max_turn_seconds=10), clock=lambda: now[0])
    assert budget.admit("run_shell_command", {"command": "ls"}).allowed

    now[0] = 11.0
    decision = budget.admit("run_shell_command", {"command": "pwd"})

    assert not decision.allowed
    assert decision.reason is LimitReason.turn_seconds
    assert decision.last_chance
    assert decision.message == STOPPED_TIME.format(s=10)


# ── The settings ─────────────────────────────────────────────────


def test_the_defaults_are_forty_calls_three_hundred_seconds_and_no_ceiling(
    tmp_path: Path,
) -> None:
    """What a turn runs under when nothing says otherwise."""
    settings = SettingsLoader.load(project_dir=tmp_path)
    assert settings.limits.max_tool_calls == 40
    assert settings.limits.max_turn_seconds is None
    assert settings.limits.effective_turn_seconds == 300
    assert settings.limits.max_turn_tokens == 0
    assert settings.limits.detect_loops is True


def test_each_limit_is_configurable(tmp_path: Path) -> None:
    """The block is read from the settings, key by key."""
    _write_limits(
        tmp_path,
        max_tool_calls=7,
        max_turn_seconds=11,
        max_turn_tokens=13,
        detect_loops=False,
    )
    settings = SettingsLoader.load(project_dir=tmp_path)
    assert settings.limits.max_tool_calls == 7
    assert settings.limits.effective_turn_seconds == 11
    assert settings.limits.max_turn_tokens == 13
    assert settings.limits.detect_loops is False


def test_the_model_timeout_still_bounds_a_turn_that_set_no_limits(tmp_path: Path) -> None:
    """``models.max_run_timeout`` is the wall clock when the block says nothing."""
    config = tmp_path / ".igni" / "config.yaml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text("models:\n  max_run_timeout: 42\n")
    settings = SettingsLoader.load(project_dir=tmp_path)
    assert settings.limits.effective_turn_seconds == 42


async def test_a_model_that_insists_after_being_told_ends_the_turn(
    tmp_path: Path, brain: Brain
) -> None:
    """The turn ends even when the model asks for another call after being told."""
    brain.same_call = True
    brain.insist = True
    rig = await _rig(tmp_path, brain, max_tool_calls=40)
    try:
        await rig.send(msg.UserMessage(id="m-1", text="keep going"))
        await asyncio.wait_for(rig.settle(), 30)

        assert brain.shown[-1].has(STOPPED_LOOP.format(tool="run_shell_command")), brain.shown[
            -1
        ].lines
        assert brain.calls < 10, f"the turn went on: {brain.calls} model calls"
        assert rig.backend.activity().state is ActivityState.IDLE
    finally:
        await rig.settle()
        await rig.stop()


def test_an_explicit_wall_clock_wins_over_the_model_timeout(tmp_path: Path) -> None:
    """Both set: ``limits.max_turn_seconds`` is the wall clock, whatever the timeout says."""
    config = tmp_path / ".igni" / "config.yaml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text("models:\n  max_run_timeout: 42\nlimits:\n  max_turn_seconds: 300\n")
    settings = SettingsLoader.load(project_dir=tmp_path)
    assert settings.limits.effective_turn_seconds == 300


@pytest.mark.parametrize(
    ("limits", "repeat", "tokens", "expected"),
    [
        (
            LimitsConfig(max_tool_calls=1, max_turn_tokens=10, max_turn_seconds=10),
            True,
            10,
            STOPPED_CALLS.format(n=1),
        ),
        (
            LimitsConfig(max_tool_calls=40, max_turn_tokens=10, max_turn_seconds=10),
            True,
            10,
            STOPPED_LOOP.format(tool="grep"),
        ),
        (
            LimitsConfig(max_tool_calls=40, max_turn_tokens=10, max_turn_seconds=10),
            False,
            10,
            STOPPED_TOKENS.format(t="10"),
        ),
    ],
    ids=["calls-over-loop-tokens-time", "loop-over-tokens-time", "tokens-over-time"],
)
def test_when_limits_trip_together_the_line_follows_the_precedence(
    limits: LimitsConfig, repeat: bool, tokens: int, expected: str
) -> None:
    """Tool calls win, then the loop, then the tokens, then the time."""
    now = [0.0]
    budget = TurnBudget(limits, clock=lambda: now[0])
    assert budget.admit("grep", {"pattern": "a"}).allowed
    budget.add_tokens(tokens)
    now[0] = 11.0

    decision = budget.admit("grep", {"pattern": "a" if repeat else "b"})

    assert not decision.allowed and decision.last_chance
    assert decision.message == expected
