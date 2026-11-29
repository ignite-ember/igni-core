"""A fork carries the turn that was in flight when the fork happened.

The session-lifecycle matrix turned this red (finding F11): ``/fork``
during a turn copied the source's run as it was, and a run that did not
finish is left out of the history Agno builds — so the fork's
conversation lost the turn that was in flight.

The turn is in the fork's history when the fork's own copy of the run is
closed the way an unfinished run is closed: the calls with no result are
declined and the run is completed.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from agno.db.base import SessionType
from agno.db.sqlite import AsyncSqliteDb
from agno.models.message import Message
from agno.run.agent import RunInput, RunOutput
from agno.run.base import RunStatus
from agno.session.agent import AgentSession

from igni_core.core.session.persistence import SessionForker
from igni_core.core.session.persistence.run_history import RunHistory

SESSION = "sess-fork-in-flight"
QUESTION = "List the open issues"
SHELL_CALL = {
    "id": "shell-1",
    "type": "function",
    "function": {"name": "run_shell_command", "arguments": '{"command": "ls"}'},
}


@pytest.fixture
def db(tmp_path: Path) -> AsyncSqliteDb:
    return AsyncSqliteDb(
        db_file=str(tmp_path / "state.db"),
        session_table="igni_sessions",
        memory_table="igni_memories",
    )


def _in_flight(status: RunStatus) -> RunOutput:
    """The run a turn was in when the fork happened: its call has no result."""
    return RunOutput(
        run_id="run-in-flight",
        agent_id="igni",
        session_id=SESSION,
        input=RunInput(input_content=QUESTION),
        messages=[
            Message(role="user", content=QUESTION),
            Message(role="assistant", content="", tool_calls=[SHELL_CALL]),
        ],
        status=status,
    )


def _session(runs: list[RunOutput]) -> AgentSession:
    return AgentSession(session_id=SESSION, agent_id="igni", runs=runs, session_data={})


async def _stored(db: AsyncSqliteDb, session_id: str) -> AgentSession:
    stored = await db.get_session(session_id=session_id, session_type=SessionType.AGENT)
    assert stored is not None
    return stored


def _history(session: AgentSession) -> list[str]:
    """The texts Agno shows the model for ``session``."""
    return [str(message.content) for message in session.get_messages()]


@pytest.mark.parametrize(
    "status", [RunStatus.paused, RunStatus.cancelled, RunStatus.error], ids=str
)
async def test_the_turn_in_flight_is_in_the_fork(db: AsyncSqliteDb, status: RunStatus) -> None:
    await RunHistory(db).save(_session([_in_flight(status)]))

    result = await SessionForker(db, SESSION).fork()

    assert result.ok
    assert QUESTION in _history(await _stored(db, result.new_session_id))


async def test_the_fork_declines_the_call_that_had_no_result(db: AsyncSqliteDb) -> None:
    await RunHistory(db).save(_session([_in_flight(RunStatus.paused)]))

    result = await SessionForker(db, SESSION).fork()

    run = (await _stored(db, result.new_session_id)).runs[0]
    assert run.status == RunStatus.completed
    declined = [m for m in run.messages if m.tool_call_id == "shell-1"]
    assert [str(m.content) for m in declined] == [
        "Blocked: the person declined 'run_shell_command'."
    ]


async def test_the_source_keeps_its_run_as_it_was(db: AsyncSqliteDb) -> None:
    await RunHistory(db).save(_session([_in_flight(RunStatus.paused)]))

    await SessionForker(db, SESSION).fork()

    source = await _stored(db, SESSION)
    assert source.runs[0].status == RunStatus.paused
    assert QUESTION not in _history(source)


async def test_a_run_that_finished_is_copied_as_it_was(db: AsyncSqliteDb) -> None:
    await RunHistory(db).save(_session([_in_flight(RunStatus.completed)]))

    result = await SessionForker(db, SESSION).fork()

    run = (await _stored(db, result.new_session_id)).runs[0]
    assert run.status == RunStatus.completed
    assert not [m for m in run.messages if m.tool_call_id == "shell-1"]
