"""The model is shown the same requests when a chat's runs are kept between turns.

Agno builds the history the model is shown from every run of the chat,
read at the start of each turn. In PostgreSQL those rows now come from
:class:`~igni_cloud.storage.cached_run_rows.CachedRunRows`, which fetches
only the rows that changed since the last read. The model must not
notice: one chat played with and without the cache shows the model
byte-identical requests on every call — a plain turn, a tool turn, a
sub-agent's turn, a turn paused on an approval that a restarted backend
continues from storage, a turn after the restart, a compaction and a turn
after it. The restart is played both ways: the cache kept, as when
another session database of the process reads the chat, and the cache
empty, as a new process starts.

The real backend, agent, tools, approvals and PostgreSQL; only the model
is a script. Needs ``IGNI_TEST_DATABASE_URL``.
"""

from __future__ import annotations

import itertools
from pathlib import Path
from typing import Any

import pytest
from agno.db.postgres import AsyncPostgresDb
from click.testing import CliRunner
from igni_cloud.storage.cached_run_rows import CachedRunRows
from igni_cloud.storage.kept_run_row import KeptRunRow
from igni_cloud.storage.run_rows_cache import RunRowsCache
from igni_cloud.storage.scoped_agno import ScopedAsyncPostgresDb

from igni_core.backend import prompt_builder
from igni_core.cli.migrate import migrate
from igni_core.core.config.models import ModelRegistry
from igni_core.core.db.providers import SharedStorages
from igni_core.core.db.scope import Tenant, tenancy
from igni_core.core.db.urls import DatabaseUrl, Dialect
from igni_core.core.hooks import untrusted
from igni_core.protocol import messages as msg
from tests.test_a_finished_run_is_stored_without_its_system_prompt import (
    FixedClock,
    Recorder,
    _as_one,
)
from tests.test_a_message_sent_during_a_turn_is_read_after_it import Rig, ScriptedModel


@pytest.fixture
def shared(postgres_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> DatabaseUrl:
    """PostgreSQL prepared as ``igni migrate`` prepares it, igni pointed at it, a person signed in."""
    url = DatabaseUrl.parse(postgres_url)
    prepared = CliRunner().invoke(
        migrate, ["--database-url", url.url, "--project-dir", str(tmp_path)]
    )
    assert prepared.exit_code == 0, prepared.output
    monkeypatch.setenv("IGNI_DATABASE_URL", url.url)
    tenancy.use(lambda: Tenant(org="acme", producer="person:ada"))
    return url


class RowsServed:
    """The run rows the reads handed on, and those of them fetched from PostgreSQL."""

    def __init__(self, patch: pytest.MonkeyPatch) -> None:
        self.served = 0
        self.fetched = 0
        read, fetch = CachedRunRows.read, CachedRunRows._fetch

        async def counted_read(reader: CachedRunRows, *args: Any) -> list[KeptRunRow]:
            rows = await read(reader, *args)
            self.served += len(rows)
            return rows

        async def counted_fetch(reader: CachedRunRows, *args: Any) -> list[KeptRunRow]:
            rows = await fetch(reader, *args)
            self.fetched += len(rows)
            return rows

        patch.setattr(CachedRunRows, "read", counted_read)
        patch.setattr(CachedRunRows, "_fetch", counted_fetch)


def _uncached(patch: pytest.MonkeyPatch) -> None:
    """Every read of a chat's runs is Agno's own, whole."""
    patch.setattr(
        ScopedAsyncPostgresDb, "_get_session_run_rows", AsyncPostgresDb._get_session_run_rows
    )
    patch.setattr(
        ScopedAsyncPostgresDb, "_get_session_runs_data", AsyncPostgresDb._get_session_runs_data
    )


async def play(
    root: Path, recorder: Recorder, patch: pytest.MonkeyPatch, *, cold_restart: bool
) -> None:
    """The chat, start to end, over one restart and one compaction."""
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
        await rig.send(msg.UserMessage(id="m-4", text="deploy it"))
        await rig.settle()
        (requirement_id,) = rig.waiting()
        session_id = rig.backend.session_id
    finally:
        await rig.settle()
        await rig.stop()
    if cold_restart:
        storage = SharedStorages.for_dialect(Dialect.POSTGRESQL)
        patch.setattr(storage, "_run_rows", RunRowsCache())
    after = await Rig(root, resume=session_id).start()
    try:
        await after.send(
            msg.HITLResponse(id="h-1", requirement_id=requirement_id, action="confirm")
        )
        await after.settle()
        await after.send(msg.UserMessage(id="m-5", text="and now?"))
        await after.settle()
        await after.send(msg.Command(id="c-1", text="/compact"))
        await after.settle()
        await after.send(msg.UserMessage(id="m-6", text="after the summary"))
        await after.settle()
    finally:
        await after.settle()
        await after.stop()


@pytest.mark.parametrize("cold_restart", [False, True], ids=["cache-kept", "cache-empty"])
async def test_the_model_is_shown_the_same_requests_when_runs_are_cached(
    shared: DatabaseUrl, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cold_restart: bool
) -> None:
    with monkeypatch.context() as before:
        _uncached(before)
        old = Recorder()
        await play(tmp_path / "before", old, before, cold_restart=cold_restart)
    rows = RowsServed(monkeypatch)
    new = Recorder()
    await play(tmp_path / "after", new, monkeypatch, cold_restart=cold_restart)

    shown = [[m["role"] for m in request] for request in new.requests]
    assert ["system", "user"] in shown, "a plain turn"
    assert any(r[-1] == "tool" and len(r) > 3 for r in shown), "a turn after a tool call"
    assert any(r[:2] == ["system", "user"] and len(r) == 2 for r in shown[1:]), "a sub-agent"
    assert "<summary_of_previous_interactions>" in str(new.requests[-1][0].get("content")), (
        "the turn after the compaction is shown its summary"
    )
    assert len(new.requests) == len(old.requests) >= 10
    assert _as_one(new.requests, tmp_path / "after") == _as_one(old.requests, tmp_path / "before")
    assert 0 < rows.fetched < rows.served, "rows were served from the cache"
