"""A chat's runs are fetched whole once, then only the rows that changed.

Agno reads every run of a chat at the start of each turn to build the
history the model is shown: ~0.57 MB at turn 100 of a chat, every turn.
:class:`~igni_cloud.storage.cached_run_rows.CachedRunRows` keeps the rows
between turns and fetches only those whose row version (``xmin``) changed.
What a read returns must be exactly what Agno's own read returns, after
every way a chat's runs are written — by this process, by another one, or
by SQL that touches nothing but the row: each test writes, then compares
the cached read with Agno's own uncached read of the same rows.

Each test but the cache's bounds needs ``IGNI_TEST_DATABASE_URL``.
"""

from __future__ import annotations

import sys
import time
import uuid
from typing import Any

import pytest
from agno.db.base import SessionType
from agno.db.postgres import AsyncPostgresDb
from agno.models.message import Message
from agno.run.agent import RunInput, RunOutput
from agno.run.base import RunStatus
from agno.session import AgentSession
from igni_cloud.storage.agno_table_cache import AgnoTableCache
from igni_cloud.storage.cached_run_rows import CachedRunRows
from igni_cloud.storage.kept_run_row import KeptRunRow
from igni_cloud.storage.postgres import PostgresStorage
from igni_cloud.storage.run_rows_cache import RunRowsCache
from igni_cloud.storage.run_rows_key import RunRowsKey
from igni_cloud.storage.scoped_agno import ScopedAsyncPostgresDb
from sqlalchemy import text

from igni_core.core.db.database import Database
from igni_core.core.db.engine import engines
from igni_core.core.db.scope import StorageScope
from igni_core.core.db.urls import DatabaseUrl
from igni_core.core.memory.manager import StorageManager
from igni_core.core.session.persistence.run_history import RunHistory
from tests.storage_backends import Scopes

TURNS = 6


@pytest.fixture(scope="module")
def prepared(postgres_url: str) -> DatabaseUrl:
    url = DatabaseUrl.parse(postgres_url)
    Database(url)
    PostgresStorage().prepare(url)
    return url


class Fetches:
    """The run texts each read fetched from PostgreSQL."""

    def __init__(self, patch: pytest.MonkeyPatch) -> None:
        self.texts = 0
        fetch = CachedRunRows._fetch

        async def counted(reader: CachedRunRows, *args: Any) -> list[KeptRunRow]:
            rows = await fetch(reader, *args)
            self.texts += len(rows)
            return rows

        patch.setattr(CachedRunRows, "_fetch", counted)

    def taken(self) -> int:
        texts, self.texts = self.texts, 0
        return texts


class Chat:
    """One scope's database with a chat in it, read through a cache of its own."""

    def __init__(self, url: DatabaseUrl, scope: StorageScope | None = None) -> None:
        self.url = url
        self.scope = scope or Scopes.fresh()
        self.cache = RunRowsCache()
        self.db = self._db(self.cache)
        self.session_id = uuid.uuid4().hex[:8]

    def another_process(self) -> ScopedAsyncPostgresDb:
        """The same scope's database as another process sees it: a cache of its own."""
        return self._db(RunRowsCache())

    def _db(self, cache: RunRowsCache) -> ScopedAsyncPostgresDb:
        return ScopedAsyncPostgresDb(
            scope=self.scope,
            tables=AgnoTableCache(),
            db_engine=engines.get_async_engine(self.url),
            session_table=StorageManager.SESSION_TABLE,
            memory_table=StorageManager.MEMORY_TABLE,
            create_schema=False,
            run_rows=cache,
        )

    def run(
        self,
        n: int,
        *,
        status: RunStatus = RunStatus.completed,
        run_id: str | None = None,
        **extra: Any,
    ) -> RunOutput:
        return RunOutput(
            run_id=run_id or f"{self.session_id}-{n}",
            agent_id="igni",
            session_id=self.session_id,
            status=status,
            input=RunInput(input_content=f"question {n}"),
            messages=[
                Message(role="user", content=f"question {n}"),
                Message(role="assistant", content=f"answer {n}"),
            ],
            content=f"answer {n}",
            **extra,
        )

    async def start(self, turns: int = TURNS) -> Chat:
        now = int(time.time())
        await RunHistory(self.db).save(
            AgentSession(
                session_id=self.session_id,
                agent_id="igni",
                runs=[self.run(n) for n in range(turns)],
                session_data={"session_name": "Port lookup"},
                created_at=now,
                updated_at=now,
            )
        )
        await self.read()
        return self

    async def read(self, session_id: str | None = None) -> list[tuple[str, str]]:
        """The cached read; asserted equal to Agno's own read of the same rows."""
        stored = self.db.stored_id(session_id or self.session_id)
        table = await self.db._get_table(table_type="runs")
        assert table is not None
        async with self.db.async_session_factory() as sess:
            cached = await self.db._get_session_run_rows(sess, table, stored)
            truth = await AsyncPostgresDb._get_session_run_rows(self.db, sess, table, stored)
        assert cached == truth
        return cached

    async def contents(self) -> list[str]:
        session = await self.db.get_session(self.session_id, SessionType.AGENT)
        assert isinstance(session, AgentSession)
        return [str(run.content) for run in session.runs or []]

    async def sql(self, statement: str, **params: Any) -> None:
        """SQL from outside Agno and igni, as an admin's erasure runs it; ``{runs}`` the runs table."""
        table = await self.db._get_table(table_type="runs")
        assert table is not None
        engine = engines.get_async_engine(self.url)
        async with engine.begin() as connection:
            await connection.execute(text(statement.format(runs=table.fullname)), params)


@pytest.fixture
async def chat(prepared: DatabaseUrl) -> Chat:
    return await Chat(prepared).start()


@pytest.fixture
def fetches(monkeypatch: pytest.MonkeyPatch) -> Fetches:
    return Fetches(monkeypatch)


# ── What a read fetches ───────────────────────────────────────────


async def test_a_chat_read_again_unchanged_fetches_no_run(chat: Chat, fetches: Fetches) -> None:
    rows = await chat.read()

    assert len(rows) == TURNS
    assert fetches.taken() == 0


async def test_the_first_read_fetches_every_run_and_a_new_turn_only_itself(
    prepared: DatabaseUrl, fetches: Fetches
) -> None:
    chat = await Chat(prepared).start()
    assert fetches.taken() == TURNS

    await chat.db.upsert_run(chat.run(TURNS), session_id=chat.session_id, run_index=TURNS)
    rows = await chat.read()

    assert [run_id for run_id, _ in rows][-1] == f"{chat.session_id}-{TURNS}"
    assert fetches.taken() == 1
    assert (await chat.contents())[-1] == f"answer {TURNS}"


async def test_writing_the_session_s_row_fetches_no_run(chat: Chat, fetches: Fetches) -> None:
    """A rename, a data key, the usage ledger: the row only, the runs untouched."""
    await chat.db.rename_session(chat.session_id, SessionType.AGENT, "Renamed")
    session = await chat.db.get_session(chat.session_id, SessionType.AGENT)
    assert isinstance(session, AgentSession)
    session.session_data = {**(session.session_data or {}), "todos": ["one"]}
    await chat.db.upsert_session(session)
    fetches.taken()

    await chat.read()

    assert fetches.taken() == 0


# ── Every way a chat's runs are written ───────────────────────────


async def test_a_run_changed_in_the_middle_is_fetched_and_stays_in_its_place(
    chat: Chat, fetches: Fetches
) -> None:
    changed = chat.run(2)
    changed.content = "answer 2, revised"
    await chat.db.upsert_run(changed, session_id=chat.session_id)

    await chat.read()

    assert fetches.taken() == 1
    assert (await chat.contents())[2] == "answer 2, revised"


async def test_a_paused_run_continued_is_fetched(chat: Chat) -> None:
    """The approval's hand-over: the paused run taken over in one conditional update."""
    paused = chat.run(TURNS, status=RunStatus.paused)
    await chat.db.upsert_run(paused, session_id=chat.session_id, run_index=TURNS)
    await chat.read()

    taken = await chat.db.update_run_if_matches(
        paused.run_id,
        chat.db.stored_id(chat.session_id),
        {"status": RunStatus.paused.value},
        {"status": RunStatus.running.value},
        user_id=chat.db.scoped_user_id,
    )

    assert taken
    rows = await chat.read()
    assert '"status": "RUNNING"' in rows[-1][1]


async def test_a_pending_run_cancelled_is_fetched(chat: Chat) -> None:
    pending = chat.run(TURNS, status=RunStatus.pending)
    await chat.db.upsert_run(pending, session_id=chat.session_id, run_index=TURNS)
    await chat.read()

    cancelled = await chat.db.cancel_pending_run(
        pending.run_id, session_id=chat.session_id, reason="stopped"
    )

    assert cancelled
    rows = await chat.read()
    assert '"status": "CANCELLED"' in rows[-1][1]


async def test_runs_cut_off_are_gone(chat: Chat) -> None:
    """A cut at a run: the runs after it deleted, one by one or together."""
    await chat.db.delete_run(f"{chat.session_id}-{TURNS - 1}")
    await chat.db.delete_runs([f"{chat.session_id}-{TURNS - 2}", f"{chat.session_id}-{TURNS - 3}"])

    rows = await chat.read()

    assert [run_id for run_id, _ in rows] == [f"{chat.session_id}-{n}" for n in range(TURNS - 3)]


async def test_a_compacted_chat_reads_empty(chat: Chat) -> None:
    """Compaction saves the session with no runs (``RunHistory``)."""
    session = await chat.db.get_session(chat.session_id, SessionType.AGENT)
    assert isinstance(session, AgentSession)
    session.runs = []

    await RunHistory(chat.db).save(session)

    assert await chat.read() == []


async def test_history_rewritten_in_another_order_reads_in_that_order(chat: Chat) -> None:
    """``RunHistory.replace_runs`` with new runs in the old ones' places."""
    session = await chat.db.get_session(chat.session_id, SessionType.AGENT)
    assert isinstance(session, AgentSession)
    session.runs = [chat.run(n) for n in (10, 11)]
    session.runs[0].run_id, session.runs[1].run_id = "b-" + chat.session_id, "a-" + chat.session_id

    await RunHistory(chat.db).save(session)

    rows = await chat.read()
    assert [run_id for run_id, _ in rows] == ["b-" + chat.session_id, "a-" + chat.session_id]


async def test_a_fork_reads_its_own_runs_and_the_source_is_unchanged(
    chat: Chat, fetches: Fetches
) -> None:
    source = await chat.db.get_session(chat.session_id, SessionType.AGENT)
    assert isinstance(source, AgentSession)
    fork_id = uuid.uuid4().hex[:8]
    source.session_id = fork_id
    source.runs = RunHistory.copied(list(source.runs or []))
    await RunHistory(chat.db).save(source)
    fetches.taken()

    forked = await chat.read(fork_id)
    kept = await chat.read()

    assert len(forked) == len(kept) == TURNS
    assert {run_id for run_id, _ in forked}.isdisjoint(run_id for run_id, _ in kept)
    assert fetches.taken() == TURNS, "the fork's runs, and none of the source's"


async def test_a_deleted_chat_is_forgotten_and_a_new_one_with_its_id_reads_its_own(
    chat: Chat,
) -> None:
    assert chat.cache.sessions == 1

    await chat.db.delete_session(chat.session_id)

    assert chat.cache.sessions == 0, "a deleted chat's runs are not kept"
    renewed = AgentSession(
        session_id=chat.session_id,
        agent_id="igni",
        runs=[chat.run(n, run_id=f"new-{chat.session_id}-{n}") for n in range(2)],
        session_data={},
        created_at=int(time.time()),
    )
    await RunHistory(chat.db).save(renewed)
    rows = await chat.read()
    assert [run_id for run_id, _ in rows] == [f"new-{chat.session_id}-{n}" for n in range(2)]


async def test_chats_deleted_together_are_forgotten(chat: Chat) -> None:
    await chat.db.delete_sessions([chat.session_id])

    assert chat.cache.sessions == 0
    assert await chat.read() == []


async def test_a_sub_agent_s_runs_are_read_with_the_turn_s(chat: Chat) -> None:
    turn = chat.run(TURNS)
    member = chat.run(TURNS + 1, parent_run_id=turn.run_id)
    await chat.db.upsert_run(turn, session_id=chat.session_id, run_index=TURNS)
    await chat.db.upsert_run(member, session_id=chat.session_id, run_index=TURNS + 1)

    rows = await chat.read()

    assert [run_id for run_id, _ in rows][-2:] == [turn.run_id, member.run_id]


# ── Writers other than this process ───────────────────────────────


async def test_a_run_written_by_another_process_is_read(chat: Chat) -> None:
    other = chat.another_process()
    await other.upsert_run(chat.run(TURNS), session_id=chat.session_id, run_index=TURNS)
    changed = chat.run(0)
    changed.content = "answer 0, from the other device"
    await other.upsert_run(changed, session_id=chat.session_id)

    await chat.read()

    contents = await chat.contents()
    assert contents[0] == "answer 0, from the other device"
    assert contents[-1] == f"answer {TURNS}"


async def test_sql_that_rewrites_a_run_to_the_same_length_in_the_same_second_is_read(
    chat: Chat,
) -> None:
    """Neither ``updated_at`` nor the length changes; the row's version does."""
    run_id = f"{chat.session_id}-1"
    await chat.sql(
        "UPDATE {runs} SET run_data = jsonb_set(run_data, '{{content}}', "
        "'\"ANSWER 1\"') WHERE run_id = :run_id",
        run_id=run_id,
    )

    await chat.read()

    assert (await chat.contents())[1] == "ANSWER 1"


async def test_runs_erased_by_sql_are_gone(chat: Chat) -> None:
    await chat.sql(
        "DELETE FROM {runs} WHERE session_id = :session_id",
        session_id=chat.db.stored_id(chat.session_id),
    )

    assert await chat.read() == []


async def test_a_read_that_does_not_build_runs_gets_agno_s_own_rows(chat: Chat) -> None:
    """``deserialize=False``: the rows as dicts, parsed from the same text."""
    changed = chat.run(3)
    changed.content = "answer 3, revised"
    await chat.db.upsert_run(changed, session_id=chat.session_id)
    table = await chat.db._get_table(table_type="runs")
    assert table is not None
    stored = chat.db.stored_id(chat.session_id)

    async with chat.db.async_session_factory() as sess:
        cached = await chat.db._get_session_runs_data(sess, table, stored)
        truth = await AsyncPostgresDb._get_session_runs_data(chat.db, sess, table, stored)
        latest = await chat.db._get_session_runs_data(sess, table, stored, limit=2)
        latest_truth = await AsyncPostgresDb._get_session_runs_data(
            chat.db, sess, table, stored, limit=2
        )

    assert cached == truth
    assert latest == latest_truth
    row = await chat.db.get_session(chat.session_id, SessionType.AGENT, deserialize=False)
    assert isinstance(row, dict)
    assert [r["content"] for r in row["runs"]][3] == "answer 3, revised"


# ── What the cache holds ──────────────────────────────────────────


def _rows(session: str, size: int, runs: int = 2) -> tuple[RunRowsKey, list[KeptRunRow]]:
    """Two runs of ``session``, together ``size`` bytes in memory."""
    key = RunRowsKey(database="db", table="runs", session_id=session)
    text = "x" * (size // runs - sys.getsizeof(""))
    return key, [KeptRunRow(run_id=f"{session}-{n}", version="1", text=text) for n in range(runs)]


def test_the_least_recently_read_chat_goes_first() -> None:
    cache = RunRowsCache(max_sessions=2, max_bytes=10_000)
    first, second, third = (_rows(s, 200) for s in "abc")
    cache.keep(*first)
    cache.keep(*second)
    assert cache.get(first[0]) is not None

    cache.keep(*third)

    assert cache.sessions == 2
    assert cache.get(second[0]) is None, "read longest ago"
    assert cache.get(first[0]) is not None
    assert cache.bytes == 400


def test_the_memory_kept_stays_under_its_bound() -> None:
    cache = RunRowsCache(max_sessions=10, max_bytes=1000)
    first, second = _rows("a", 600), _rows("b", 300)
    cache.keep(*first)
    cache.keep(*second)
    assert cache.bytes == 900

    cache.keep(*_rows("c", 200))

    assert cache.get(first[0]) is None
    assert cache.bytes == 500


def test_a_chat_bigger_than_the_bound_is_not_kept_and_pushes_out_no_other() -> None:
    cache = RunRowsCache(max_sessions=10, max_bytes=1000)
    key, rows = _rows("a", 200)
    other = _rows("b", 200)
    cache.keep(key, rows)
    cache.keep(*other)

    cache.keep(key, _rows("a", 1200)[1])

    assert cache.get(key) is None, "its old rows go too"
    assert cache.get(other[0]) == other[1]
    assert cache.bytes == 200


def test_a_chat_kept_again_replaces_what_it_held() -> None:
    cache = RunRowsCache()
    key, rows = _rows("a", 200)
    cache.keep(key, rows)

    cache.keep(key, rows[:1])

    assert cache.get(key) == rows[:1]
    assert cache.bytes == 100
    cache.forget(key)
    assert (cache.sessions, cache.bytes) == (0, 0)


def test_text_beyond_ascii_is_counted_by_the_memory_it_takes() -> None:
    cache = RunRowsCache()
    key = RunRowsKey(database="db", table="runs", session_id="a")
    text = "\u4e2d" * 100

    cache.keep(key, [KeptRunRow(run_id="r", version="1", text=text)])

    assert cache.bytes == sys.getsizeof(text) > 200


def test_the_process_s_session_databases_share_one_cache() -> None:
    storage = PostgresStorage()
    url = DatabaseUrl.parse("postgresql://igni@localhost:5432/igni")
    first, second = (
        storage.agno_db(
            url=url,
            scope=Scopes.fresh(),
            session_table=StorageManager.SESSION_TABLE,
            memory_table=StorageManager.MEMORY_TABLE,
        )
        for _ in range(2)
    )

    assert first._run_rows._cache is second._run_rows._cache
