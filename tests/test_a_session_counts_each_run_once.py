"""A session's tokens: a run counts once, no save loses a total, a cancelled run keeps its calls."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from agno.agent import Agent
from agno.agent import _storage as agent_storage
from agno.db.sqlite import AsyncSqliteDb
from agno.metrics import RunMetrics
from agno.models.openai.like import OpenAILike
from agno.run.base import RunStatus
from agno.run.team import TeamRunOutput
from agno.session.team import TeamSession
from agno.team import Team
from agno.team import _session as team_session

from igni_core.core.session.persistence.data_service import SessionDataService
from igni_core.core.session.persistence.usage_store import SessionUsageStore
from tests.session_factory import build_session

PROMPT_TOKENS = 100
"""Prompt tokens every reply reports."""
COMPLETION_TOKENS = 10
"""Completion tokens every reply reports."""


class ScriptedServer:
    """An OpenAI-compatible endpoint that answers every request with the same usage."""

    def __init__(self) -> None:
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 — http.server's name
                self.rfile.read(int(self.headers["Content-Length"]))
                payload = json.dumps(
                    {
                        "id": "c",
                        "object": "chat.completion",
                        "created": 0,
                        "model": "m",
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": "done"},
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {
                            "prompt_tokens": PROMPT_TOKENS,
                            "completion_tokens": COMPLETION_TOKENS,
                            "total_tokens": PROMPT_TOKENS + COMPLETION_TOKENS,
                        },
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args: object) -> None:
                return

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._httpd.server_address[1]}/v1"
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


@pytest.fixture(scope="module")
def composed(tmp_path_factory: pytest.TempPathFactory) -> None:
    """A real session's composition, which is where igni corrects Agno's count."""
    build_session(tmp_path_factory.mktemp("session"))


@pytest.fixture
def serve() -> Iterator[ScriptedServer]:
    """The scripted model the agent talks to."""
    server = ScriptedServer()
    yield server
    server.close()


def _agent(url: str, db_file: Path) -> Agent:
    """An agent with a session of its own, on the scripted model."""
    return Agent(
        model=OpenAILike(id="m", base_url=url, api_key="k"),
        db=AsyncSqliteDb(db_file=str(db_file)),
        session_id="s",
        telemetry=False,
    )


@pytest.mark.usefixtures("composed")
def test_a_run_stored_again_is_counted_once(serve, tmp_path):
    """A run Agno stores twice is one run's worth of tokens, not two."""
    agent = _agent(serve.url, tmp_path / "s.db")

    async def run_and_store_again() -> Any:
        run = await agent.arun("go")
        session = await agent.aget_session("s")
        # Agno stores a finished run again when the session is saved after it.
        agent_storage.update_session_metrics(agent, session, run)
        await agent.asave_session(session)
        return await agent.aget_session("s")

    session = asyncio.run(run_and_store_again())

    totals = session.session_data["session_metrics"]
    assert totals["input_tokens"] == PROMPT_TOKENS
    assert totals["total_tokens"] == PROMPT_TOKENS + COMPLETION_TOKENS


@pytest.mark.usefixtures("composed")
def test_a_save_that_carries_older_totals_loses_nothing(serve, tmp_path):
    """A save that lands after a newer one keeps the newer run's usage."""
    agent = _agent(serve.url, tmp_path / "s.db")

    async def stale_save() -> Any:
        await agent.arun("one")
        stale = await agent.aget_session("s")
        await agent.arun("two")
        # The save that was already on its way lands now, carrying older totals.
        await agent.asave_session(stale)
        return await agent.aget_session("s")

    session = asyncio.run(stale_save())

    totals = session.session_data["session_metrics"]
    assert totals["input_tokens"] == 2 * PROMPT_TOKENS


@pytest.mark.usefixtures("composed")
def test_a_cancelled_run_keeps_what_its_calls_used():
    """A cancelled run's finished calls are the session's: the tokens were spent."""
    team = Team(members=[], telemetry=False)
    session = TeamSession(session_id="s", session_data={})
    run = TeamRunOutput(run_id="r", status=RunStatus.completed, metrics=RunMetrics(input_tokens=7))

    team_session.update_session_metrics(team, session, run)
    assert session.session_data["session_metrics"]["input_tokens"] == 7

    run.status = RunStatus.cancelled
    team_session.update_session_metrics(team, session, run)

    totals = session.session_data.get("session_metrics") or {}
    assert totals.get("input_tokens", 0) == 7


@pytest.mark.usefixtures("composed")
def test_a_run_that_paused_keeps_what_its_calls_used():
    """A run that paused keeps the calls it finished: it goes on and ends later."""
    team = Team(members=[], telemetry=False)
    session = TeamSession(session_id="s", session_data={})
    run = TeamRunOutput(run_id="r", status=RunStatus.paused, metrics=RunMetrics(input_tokens=7))

    team_session.update_session_metrics(team, session, run)

    totals = session.session_data.get("session_metrics") or {}
    assert totals.get("input_tokens", 0) == 7


@pytest.mark.usefixtures("composed")
def test_a_paused_run_that_ends_says_the_whole_and_is_counted_once():
    """A run that paused keeps what its calls used; its ending does not count that twice."""
    team = Team(members=[], telemetry=False)
    session = TeamSession(session_id="s", session_data={})
    run = TeamRunOutput(run_id="r", status=RunStatus.paused, metrics=RunMetrics(input_tokens=7))

    team_session.update_session_metrics(team, session, run)
    assert session.session_data["session_metrics"]["input_tokens"] == 7

    run.status = RunStatus.completed
    run.metrics = RunMetrics(input_tokens=12)
    team_session.update_session_metrics(team, session, run)

    assert session.session_data["session_metrics"]["input_tokens"] == 12


@pytest.mark.usefixtures("composed")
def test_the_calls_of_a_run_are_counted_as_they_finish(tmp_path):
    """A run's calls are counted as they finish, so a run that never ends still counts."""
    store = SessionUsageStore(
        SessionDataService(AsyncSqliteDb(db_file=str(tmp_path / "s.db")), "s")
    )

    async def call_twice() -> dict[str, Any]:
        await store.record("r", PROMPT_TOKENS, COMPLETION_TOKENS)
        await store.record("r", PROMPT_TOKENS, COMPLETION_TOKENS)
        loaded = await store.load()
        return dict(loaded.value or {})

    ledger = asyncio.run(call_twice())

    assert ledger["r"]["observed"]["input_tokens"] == 2 * PROMPT_TOKENS
    assert ledger["r"]["observed"]["output_tokens"] == 2 * COMPLETION_TOKENS


@pytest.mark.usefixtures("composed")
def test_two_calls_that_finish_beside_each_other_are_both_counted(tmp_path):
    """Two calls that finish at the same time both land in the run's entry."""
    store = SessionUsageStore(
        SessionDataService(AsyncSqliteDb(db_file=str(tmp_path / "s.db")), "s")
    )

    async def call_twice() -> dict[str, Any]:
        await asyncio.gather(
            store.record("r", PROMPT_TOKENS, COMPLETION_TOKENS),
            store.record("r", PROMPT_TOKENS, COMPLETION_TOKENS),
        )
        loaded = await store.load()
        return dict(loaded.value or {})

    ledger = asyncio.run(call_twice())

    assert ledger["r"]["observed"]["input_tokens"] == 2 * PROMPT_TOKENS


@pytest.mark.usefixtures("composed")
def test_a_run_that_reported_its_usage_is_not_counted_again(serve, tmp_path):
    """A finished call and the run that reported it are one call's worth of tokens."""
    agent = _agent(serve.url, tmp_path / "s.db")
    store = SessionUsageStore(
        SessionDataService(AsyncSqliteDb(db_file=str(tmp_path / "s.db")), "s")
    )

    async def run_and_observe() -> Any:
        run = await agent.arun("go")
        await store.record(run.run_id, PROMPT_TOKENS, COMPLETION_TOKENS)
        session = await agent.aget_session("s")
        return session.session_data["session_metrics"]

    totals = asyncio.run(run_and_observe())

    assert totals["input_tokens"] == PROMPT_TOKENS
