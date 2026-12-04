"""A team member whose run failed is reported, whichever way the team ran it.

A ``tasks`` team runs parallel tasks without streaming them: a member
whose model refused the request (a provider 400) sent no event at all,
so its card never showed, the parent got only the leader's answer, and
the spawn's audit entry said nothing failed (igni-core 1.0.17). The
failed run is still in the team's store; it is now read back after the
stream, and the member is reported as a streamed failure is: a card
that ends as an error with the reason, the words a failed
``spawn_agent`` answers with, and a failed spawn in the audit.
"""

from __future__ import annotations

import itertools
from types import SimpleNamespace
from typing import Any

import agno.team.task as agno_task
import pytest
from agno.run.base import RunStatus

from igni_core.core.tools.orchestrate import _build_agno_team
from igni_core.core.tools.orchestrate_events import (
    AgentCompletedEvent,
    AgentStartedEvent,
    RunErrorEvent,
)
from igni_core.core.tools.orchestrate_modes import TeamMode
from igni_core.core.tools.orchestrate_spawn_team import TeamSpawn
from igni_core.core.tools.orchestrate_spawn_types import TeamSpec
from igni_core.core.tools.orchestrate_stream_context import StreamContext, StreamSinks
from igni_core.core.tools.orchestrate_streaming import run_team_streaming
from igni_core.core.tools.orchestrate_symbols import MEMBER_RUN_ERROR_TYPE
from igni_core.core.tools.orchestrate_team_stream import TeamStreamHandler
from tests.anthropic_stub import Reply, StubMessagesApi, ToolUse
from tests.claude_team_rig import ShellLog, database, member, model

REFUSAL = "tools.0.custom: unexpected field"
FAILED_LINE = "Error running sub-agent 'architect': "


def _call(call_id: str, name: str, **args: Any) -> ToolUse:
    return ToolUse(id=call_id, name=name, input=args)


def _leader(mode: TeamMode) -> list[Reply]:
    if mode is TeamMode.TASKS:
        return [
            Reply(
                tool_uses=[
                    _call("c1", "create_task", title="map", assignee="explorer"),
                    _call("c2", "create_task", title="design", assignee="architect"),
                ]
            ),
            Reply(
                tool_use=_call("x1", "execute_tasks_parallel", task_ids=["task1-00", "task2-00"])
            ),
            Reply(tool_use=_call("m1", "mark_all_complete", summary="done")),
            Reply(text="Final."),
        ]
    return [
        Reply(
            tool_uses=[
                _call("d1", "delegate_task_to_member", member_id="explorer", task="map"),
                _call("d2", "delegate_task_to_member", member_id="architect", task="design"),
            ]
        ),
        Reply(text="Final."),
    ]


async def _run(mode: TeamMode, monkeypatch: pytest.MonkeyPatch) -> tuple[str, list[str], list[Any]]:
    ids = itertools.count(1)
    monkeypatch.setattr(agno_task, "uuid4", lambda: f"task{next(ids)}-0000-0000")
    shell_log = ShellLog()
    db = database()
    emitted: list[Any] = []
    with (
        StubMessagesApi(*_leader(mode)) as lead,
        StubMessagesApi(Reply(text="The map.")) as explorer,
        StubMessagesApi(Reply(refusal=REFUSAL)) as architect,
    ):
        members = [
            member("explorer", explorer.url, db, shell_log),
            member("architect", architect.url, db, shell_log),
        ]
        team = _build_agno_team(
            TeamSpec(
                name="review",
                mode=mode,
                members=members,
                model=model(lead.url),
                db=db,
                max_iterations=3,
            )
        )
        result, log = await run_team_streaming(
            StreamContext(
                runnable=team,
                task="review",
                agent_path=["t"],
                sinks=StreamSinks(on_progress=emitted.append),
                team_mode=mode,
            )
        )
    return result, log, emitted


@pytest.mark.parametrize("mode", [TeamMode.TASKS, TeamMode.COORDINATE])
async def test_the_parent_is_told_which_member_failed_and_why(
    mode: TeamMode, monkeypatch: pytest.MonkeyPatch
) -> None:
    result, _log, _emitted = await _run(mode, monkeypatch)

    assert result.startswith("Final.\n\n")
    assert result.count(FAILED_LINE) == 1
    assert REFUSAL in result.split(FAILED_LINE, 1)[1]


@pytest.mark.parametrize("mode", [TeamMode.TASKS, TeamMode.COORDINATE])
async def test_the_failed_member_s_card_ends_as_an_error_with_the_reason(
    mode: TeamMode, monkeypatch: pytest.MonkeyPatch
) -> None:
    _result, _log, emitted = await _run(mode, monkeypatch)

    architect = [e for e in emitted if e.agent_path == "t.architect"]
    assert [type(e) for e in architect] == [AgentStartedEvent, RunErrorEvent, AgentCompletedEvent]
    assert REFUSAL in architect[1].error
    assert architect[2].is_error


@pytest.mark.parametrize("mode", [TeamMode.TASKS, TeamMode.COORDINATE])
async def test_the_spawn_s_audit_entry_records_the_failure(
    mode: TeamMode, monkeypatch: pytest.MonkeyPatch
) -> None:
    _result, log, _emitted = await _run(mode, monkeypatch)

    spawn = TeamSpawn.__new__(TeamSpawn)
    assert spawn._failure_type(log) == MEMBER_RUN_ERROR_TYPE
    assert "  ├─ [architect]" in log


class _Stored:
    """A finished team whose store holds one failed member run."""

    def __init__(self, *runs: Any) -> None:
        self._session = SimpleNamespace(runs=list(runs))

    def arun(self, task: str, *, stream: bool = True) -> Any:
        return self._play()

    @staticmethod
    async def _play() -> Any:
        return
        yield

    async def aget_session(self, *, session_id: str) -> Any:
        return self._session

    async def aget_run_output(self, *, run_id: str, session_id: str) -> Any:
        return SimpleNamespace(content="Final.", status=RunStatus.completed)


def _run_of(
    name: str, *, parent: str | None = "team-run", status: RunStatus = RunStatus.error
) -> Any:
    return SimpleNamespace(
        agent_name=name, parent_run_id=parent, status=status, content=f"{name} broke"
    )


async def test_a_member_already_reported_by_its_event_is_not_reported_twice() -> None:
    emitted: list[Any] = []
    handler = TeamStreamHandler(
        StreamContext(
            runnable=_Stored(
                _run_of("architect"),
                _run_of("explorer", status=RunStatus.completed),
                _run_of("tester", parent="another-run"),
                _run_of(""),
            ),
            task="review",
            agent_path=["t"],
            sinks=StreamSinks(on_progress=emitted.append),
        )
    )
    handler.state.current_run_id, handler.state.current_session_id = "team-run", "s"
    handler.state.record_member_error("architect", "streamed reason")
    handler.state.member("explorer")

    await handler._settle_after_stream()

    assert emitted == []
    assert [(m.name, m.error) for m in handler.state.members] == [
        ("architect", "streamed reason"),
        ("explorer", ""),
    ]


async def test_a_team_without_its_run_ids_reads_no_member_runs() -> None:
    handler = TeamStreamHandler(
        StreamContext(
            runnable=_Stored(_run_of("review", parent=None)), task="review", agent_path=["t"]
        )
    )

    await handler._settle_after_stream()

    assert handler.state.members == []
