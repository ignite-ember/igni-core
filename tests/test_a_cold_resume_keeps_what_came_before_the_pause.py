"""A spawn continued after a restart keeps everything it did before its pause.

The backend dies while a spawned agent (or a team member) waits on an
approval; a new backend continues it when the person answers
(``backend/cold_spawn_resume.py``). Before the pause the agent wrote text
and called a tool; after it, the paused tool runs and the agent writes the
rest. The new backend's handler streams only what comes after the pause,
and Agno's stored copy of the run's answer holds only that too, so the
parent was handed what the agent wrote after the approval (5009 of 8015
characters in the field). The text before it lives on in the stored run's
messages; the parent now gets both.

Across the restart the work is kept, not redone: the tool called before
the pause is not called again and its result reaches the continued model
call, the paused tool runs once, the main agent finishes with the spawn's
whole answer, and the spawn's card goes on under the same card id, its
events from before the pause still in the session's event log.
"""

from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from agno.agent import Agent
from agno.models.message import Message
from agno.models.response import ModelResponse
from agno.run import agent as agent_events
from agno.run.agent import RunOutput
from agno.tools import tool

from igni_core.backend.cold_spawn_resume import ColdSpawnResume
from igni_core.backend.hitl_controller import HitlController
from igni_core.backend.pending_requirements_store import PendingRequirementsStore
from igni_core.backend.team_wiring import TeamWiring
from igni_core.core.approvals.journal import ApprovalJournal
from igni_core.core.config.settings import Settings
from igni_core.core.db.urls import DatabaseUrl
from igni_core.core.hooks.turn_results import TurnResultHook
from igni_core.core.session.event_log import SessionEventLog
from igni_core.core.session.event_log_schema import TeamProgressEntry
from igni_core.core.session.persistence.facade import SessionPersistence
from igni_core.core.session.schemas import PermissionModeSwitch
from igni_core.core.sub_agent_hitl import SubAgentHITLCoordinator
from igni_core.core.tools.orchestrate import OrchestrateTools
from igni_core.core.tools.orchestrate_budget import SpawnBudget
from igni_core.core.tools.orchestrate_events import OrchestrateEvent
from igni_core.core.tools.orchestrate_resumed_agent_stream import ResumedSubAgentStreamHandler
from igni_core.core.tools.orchestrate_stream_context import ResumeSpec, StreamContext
from igni_core.core.tools.orchestrate_stream_finalize import RunFinalizer
from igni_core.protocol import messages as msg
from tests.test_an_approval_resumes_after_a_cold_restart import (
    SESSION,
    Collect,
    FakeHooks,
    Script,
    ScriptedModel,
    Store,
    _bare,
    _call,
    _tool_results,
    _until_waiting,
)

MAIN = "igni"
BEFORE_NOTE = "Looking around first. " + "a" * 1500
BEFORE_ASK = " Now the build goes. " + "b" * 1500
AFTER = " All clean: " + "c" * 2000
LEADER_BEFORE = "Splitting the work. " + "d" * 800


class Side:
    """What the tools did, across both backends."""

    def __init__(self) -> None:
        self.calls: list[str] = []


def _scribe_tools(side: Side, stuck: bool = False) -> list[Any]:
    def take_note(text: str) -> str:
        """Write a note."""
        side.calls.append(f"note {text}")
        return f"noted {text}"

    @tool(requires_confirmation=True)
    def remove_build() -> str:
        """Remove the build directory."""
        side.calls.append("remove build")
        return "build removed"

    @tool(requires_confirmation=True, name="remove_build")
    async def remove_build_stuck() -> str:
        """Remove the build directory."""
        side.calls.append("remove build started")
        await asyncio.Event().wait()
        return "never"

    return [take_note, remove_build_stuck if stuck else remove_build]


def _scribe(messages: list[Message]) -> ModelResponse:
    """Writes, notes, writes, asks to remove the build, then writes what it saw."""
    results = _tool_results(messages)
    if not results:
        response = _call("call-note", "take_note", text="layout")
        response.content = BEFORE_NOTE
        return response
    if len(results) == 1:
        response = _call("call-remove", "remove_build")
        response.content = BEFORE_ASK
        return response
    return ModelResponse(content=AFTER + " saw " + " / ".join(results))


def _writer(messages: list[Message]) -> ModelResponse:
    results = _tool_results(messages)
    if not results:
        return ModelResponse(content="writer wrote the notes")
    return ModelResponse(content="writer done")


def _leader(mode: str) -> Script:
    """Writes, delegates to both members, then writes what they answered."""

    def script(messages: list[Message]) -> ModelResponse:
        results = _tool_results(messages)
        if results:
            return ModelResponse(content=" team done: " + " / ".join(results))
        if mode == "broadcast":
            response = _call("call-delegate", "delegate_task_to_members", task="go")
            response.content = LEADER_BEFORE
            return response
        return ModelResponse(
            content=LEADER_BEFORE,
            tool_calls=[
                {
                    "id": f"call-delegate-{member}",
                    "type": "function",
                    "function": {
                        "name": "delegate_task_to_member",
                        "arguments": f'{{"member_id": "{member}", "task": "{member}: go"}}',
                    },
                }
                for member in ("scribe", "writer")
            ],
        )

    return script


def _main_spawns(messages: list[Message]) -> ModelResponse:
    results = _tool_results(messages)
    if not results:
        return _call("call-spawn", "spawn_agent", task="tidy the build", agent_name="scribe")
    return ModelResponse(content=f"Main finished after: {results[-1]}")


def _main_spawns_team(mode: str) -> Script:
    def script(messages: list[Message]) -> ModelResponse:
        results = _tool_results(messages)
        if not results:
            return _call(
                "call-team",
                "spawn_team",
                task="tidy and write",
                agent_names="scribe,writer",
                mode=mode,
            )
        return ModelResponse(content=f"Main finished after: {results[-1]}")

    return script


def _leader_registry(mode: str) -> type:
    """The model registry a spawned team's leader comes from, scripted."""

    class LeaderRegistry:
        def __init__(self, settings: Any) -> None:
            del settings

        def get_model(self) -> Any:
            return ScriptedModel(_leader(mode))

    return LeaderRegistry


class Pool:
    """The agent pool: ``scribe`` asks before removing the build, ``writer`` never asks."""

    def __init__(self, db: Any, side: Side, stuck: bool = False) -> None:
        self._db = db
        self._side = side
        self._stuck = stuck
        self.budget = SpawnBudget(max_agents=10)

    @property
    def db(self) -> Any:
        return self._db

    def get(self, name: str) -> Agent | None:
        if name == "scribe":
            return Agent(
                name="scribe",
                model=ScriptedModel(_scribe),
                tools=_scribe_tools(self._side, self._stuck),
                db=self._db,
            )
        if name == "writer":
            return Agent(name="writer", model=ScriptedModel(_writer), db=self._db)
        return None

    def missing(self, name: str) -> str:
        return f"Agent '{name}' not found"

    def get_entry(self, name: str) -> Any:
        return None


class Backend:
    """One backend's objects on the shared databases, wired as a session wires them."""

    def __init__(self, store: Store, side: Side, script: Script, stuck: bool = False) -> None:
        self.agno_db = store.agno()
        journal = ApprovalJournal(store.state())
        self.store = PendingRequirementsStore(journal, session_id=lambda: SESSION)
        self.store.restore(SESSION)
        self.coordinator = SubAgentHITLCoordinator()
        self.coordinator.attach_journal(journal, lambda: SESSION)
        self.coordinator.restore(SESSION)
        self.pool = Pool(self.agno_db, side, stuck)
        tools = OrchestrateTools(
            pool=self.pool,
            settings=Settings(),
            session_id=SESSION,
            hitl_coordinator=self.coordinator,
            budget=self.pool.budget,
        )
        self.main = Agent(
            name=MAIN,
            model=ScriptedModel(script),
            tools=[tools],
            db=self.agno_db,
            session_id=SESSION,
            tool_hooks=[TurnResultHook(self.coordinator)],
        )
        self.persistence = SessionPersistence(self.agno_db, SESSION)
        self.collect = Collect()
        self.session = SimpleNamespace(
            session_id=SESSION,
            sub_agent_hitl=self.coordinator,
            main_team=self.main,
            main_team_wirings=[],
            pool=self.pool,
            permission_evaluator=None,
            hook_executor=FakeHooks(),
            set_permission_mode=lambda mode: PermissionModeSwitch(text=mode),
            persistence=self.persistence,
            event_log_store=SessionEventLog(lambda: self.persistence),
        )
        TeamWiring(self.session).wire_event_log()
        self.shown: list[OrchestrateEvent] = []
        tools.wiring.sinks.on_progress = self.shown.append
        self.hitl = HitlController(self.session, self.store, stream_factory=self.collect)

    async def open_chat(self) -> None:
        """Read the session's event log back, as a started session does."""
        self.session.event_log_store.restore(await self.persistence.load_event_log())

    def cards(self) -> list[TeamProgressEntry]:
        return [e for e in self.session.event_log_store.events if isinstance(e, TeamProgressEntry)]

    async def answer(self, requirement_id: str) -> list[msg.Message]:
        decision = msg.HITLDecision(requirement_id=requirement_id, action="confirm")
        replies = [m async for m in self.hitl.resolve_batch([decision])]
        # What ``RunController`` does once the continued run ends.
        await self.persistence.save_event_log(self.session.event_log_store.events)
        return replies


async def _paused(
    store: Store, side: Side, script: Script, stuck: bool = False
) -> tuple[Backend, Any, asyncio.Task]:
    """A backend whose main agent's spawn waits on the scribe's approval."""
    before = Backend(store, side, script, stuck)

    async def run_main() -> None:
        async for _ in before.main.arun("tidy up", stream=True, stream_events=True):
            pass

    running = asyncio.create_task(run_main())
    [request] = await _until_waiting(before.coordinator)
    assert request.tool_name == "remove_build"
    for _ in range(100):  # the log written at the pause
        await asyncio.sleep(0.01)
        if await before.persistence.load_event_log():
            break
    return before, request, running


async def test_a_spawn_continued_after_a_restart_keeps_what_it_did_before_the_pause(
    database_url: DatabaseUrl, tmp_path: Path
):
    side = Side()
    store = Store(database_url, tmp_path)
    before, request, running = await _paused(store, side, _main_spawns)
    assert side.calls == ["note layout"]
    [card_id] = {e.card_id for e in before.shown}
    assert card_id
    dead = before  # the backend dies with the main agent mid-call

    after = Backend(store, side, _main_spawns)
    await after.open_chat()
    kept = after.cards()
    assert kept, "the card's events from before the pause outlive the backend"
    assert {e.payload.card_id for e in kept} == {card_id}
    replies = await after.answer(request.requirement_id)
    assert not [r for r in replies if isinstance(r, msg.Error)], replies

    assert side.calls == ["note layout", "remove build"], "nothing done before is done again"
    final = _bare(after.collect.completed_content())
    answer = final.split("Response:\n", 1)[1]
    assert answer.startswith(BEFORE_NOTE + BEFORE_ASK + AFTER), answer[:200]
    assert answer.count(BEFORE_NOTE) == 1
    assert "saw noted layout / build removed" in answer, "the continued call saw both results"
    assert after.shown, "the continued spawn reports to the window"
    assert {e.card_id for e in after.shown} == {card_id}, "on the card it had"
    assert {e.agent_path for e in after.shown} <= {e.agent_path for e in before.shown}
    await after.open_chat()
    replay = after.cards()
    assert replay[: len(kept)] == kept
    assert len(replay) > len(kept)
    assert {e.payload.card_id for e in replay} == {card_id}

    await _ended(running, dead)


@pytest.mark.parametrize("mode", ["coordinate", "broadcast"])
async def test_a_team_continued_after_a_restart_keeps_what_it_did_before_the_pause(
    database_url: DatabaseUrl, tmp_path: Path, monkeypatch, mode: str
):
    monkeypatch.setattr("igni_core.core.tools.orchestrate.ModelRegistry", _leader_registry(mode))
    side = Side()
    store = Store(database_url, tmp_path)
    before, request, running = await _paused(store, side, _main_spawns_team(mode))
    assert side.calls == ["note layout"]
    [card_id] = {e.card_id for e in before.shown}
    dead = before

    after = Backend(store, side, _main_spawns_team(mode))
    await after.open_chat()
    kept = after.cards()
    assert kept and {e.payload.card_id for e in kept} == {card_id}
    replies = await after.answer(request.requirement_id)
    assert not [r for r in replies if isinstance(r, msg.Error)], replies

    assert side.calls == ["note layout", "remove build"]
    final = _bare(after.collect.completed_content())
    answer = final.split("Response:\n", 1)[1]
    assert answer.startswith(LEADER_BEFORE + " team done: "), "the team's own text, whole"
    assert answer.count(LEADER_BEFORE) == 1
    if mode == "broadcast":
        # Each member's answer, as a spawned agent's: all it wrote, before and after.
        assert f"[Agent: scribe]\nResponse:\n{BEFORE_NOTE}{BEFORE_ASK}{AFTER} saw " in answer
        assert answer.count(BEFORE_NOTE) == 1
        assert "[Agent: writer]\nResponse:\nwriter wrote the notes" in answer
    assert {e.card_id for e in after.shown} == {card_id}
    await after.open_chat()
    replay = after.cards()
    assert replay[: len(kept)] == kept and len(replay) > len(kept)

    await _ended(running, dead)


async def _ended(running: asyncio.Task, dead: Backend) -> None:
    """Cancel the dead backend's run, let Agno store it as cancelled, then close its database."""
    running.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await running
    await asyncio.gather(
        *(t for t in asyncio.all_tasks() if t is not asyncio.current_task()),
        return_exceptions=True,
    )
    await dead.agno_db.close()


async def _continuing(store: Store, side: Side, script: Script) -> tuple[Backend, asyncio.Task]:
    """A backend that dies while the scribe's approved tool still runs."""
    before, request, running = await _paused(store, side, script, stuck=True)
    await before.coordinator.resolve(request.requirement_id, "confirm")
    for _ in range(200):
        if "remove build started" in side.calls:
            break
        await asyncio.sleep(0.01)
    assert "remove build started" in side.calls
    return before, running


async def test_a_spawn_cut_while_continuing_answers_with_what_it_wrote(
    database_url: DatabaseUrl, tmp_path: Path
):
    side = Side()
    store = Store(database_url, tmp_path)
    dead, running = await _continuing(store, side, _main_spawns)

    after = Backend(store, side, _main_spawns, stuck=True)
    replies = [m async for m in after.hitl.resume_interrupted()]
    assert not [r for r in replies if isinstance(r, msg.Error)], replies

    final = _bare(after.collect.completed_content())
    assert final.startswith("Main finished after: [Agent: scribe]")
    answer = final.split("Response:\n", 1)[1]
    assert answer.startswith(BEFORE_NOTE + BEFORE_ASK + "\n\n" + ColdSpawnResume.INTERRUPTED_SPAWN)
    assert answer.count(BEFORE_NOTE) == 1
    assert side.calls == ["note layout", "remove build started"], "nothing is run again"

    await _ended(running, dead)


@pytest.mark.parametrize("mode", ["coordinate", "broadcast"])
async def test_a_team_cut_while_continuing_answers_with_what_it_wrote(
    database_url: DatabaseUrl, tmp_path: Path, monkeypatch, mode: str
):
    monkeypatch.setattr("igni_core.core.tools.orchestrate.ModelRegistry", _leader_registry(mode))
    side = Side()
    store = Store(database_url, tmp_path)
    dead, running = await _continuing(store, side, _main_spawns_team(mode))

    after = Backend(store, side, _main_spawns_team(mode), stuck=True)
    replies = [m async for m in after.hitl.resume_interrupted()]
    assert not [r for r in replies if isinstance(r, msg.Error)], replies

    final = _bare(after.collect.completed_content())
    answer = final.split("Response:\n", 1)[1]
    assert answer.startswith(LEADER_BEFORE), "the team's own text first"
    assert answer.count(LEADER_BEFORE) == 1
    assert answer.endswith("\n\n" + ColdSpawnResume.INTERRUPTED_SPAWN)
    if mode == "broadcast":
        assert f"[Agent: scribe]\nResponse:\n{BEFORE_NOTE}{BEFORE_ASK}" in answer
        assert "[Agent: writer]\nResponse:\nwriter wrote the notes" in answer
    assert side.calls == ["note layout", "remove build started"]

    await _ended(running, dead)


def test_what_a_run_wrote_is_its_own_assistant_text_in_order():
    """Earlier runs' history and the tools' results are not the run's own words."""
    run = SimpleNamespace(
        messages=[
            Message(role="user", content="an earlier ask", from_history=True),
            Message(role="assistant", content="an earlier answer", from_history=True),
            Message(role="system", content="the prompt"),
            Message(role="user", content="the ask"),
            Message(role="assistant", content="first, "),
            Message(role="tool", content="a result"),
            Message(role="assistant", content="then."),
        ]
    )

    assert RunFinalizer.written(run) == "first, then."
    assert RunFinalizer.written(None) == ""


class _PausedAgent:
    """A sub-agent whose paused run wrote ``before`` and whose continuation writes ``after.``."""

    def __init__(self, before: str) -> None:
        self.stored = SimpleNamespace(
            content="after.",
            status="COMPLETED",
            messages=[
                Message(role="user", content="the task"),
                Message(role="assistant", content=before),
                Message(role="tool", content="a result"),
            ],
        )

    def acontinue_run(self, **_: Any) -> Any:
        async def stream() -> Any:
            yield agent_events.RunContentEvent(run_id="run-1", session_id="s", content="after.")

        return stream()

    async def aget_run_output(self, **_: Any) -> Any:
        return self.stored

    async def aget_last_run_output(self, **_: Any) -> Any:
        return self.stored


@pytest.mark.parametrize("rebuilt", [False, True], ids=["stored", "rebuilt"])
async def test_a_continued_run_answers_with_what_it_wrote_before_and_after(rebuilt: bool):
    """By run id from the store, or from a run rebuilt from the call that waited."""
    agent = _PausedAgent("before, ")
    run_response = RunOutput(messages=agent.stored.messages) if rebuilt else None
    if rebuilt:
        agent.stored.messages = []
    handler = ResumedSubAgentStreamHandler(
        StreamContext(runnable=agent, agent_path=["planner"]),
        ResumeSpec(run_id="run-1", session_id="s", run_response=run_response),
    )

    result, _log = await handler.run()

    assert result == "before, after."
