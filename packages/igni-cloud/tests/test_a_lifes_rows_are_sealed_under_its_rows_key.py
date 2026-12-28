"""A producer life's rows are sealed under the rows key Fleet keeps for it.

``docs/CLOUD.md`` §9, "Sealed rows". Everything someone wrote — messages,
prompts, tool calls and results, memories, settings, titles, uploads — is
AES-256-GCM ciphertext in the organisation's database; the ids, scope and
times rows are found by stay as they are. Fleet destroys the life's rows
key when it erases the life, and from then on every copy of the rows, a
backup's included, is unreadable. The cloud opens no database without
the key. The parts in the database need ``IGNI_TEST_DATABASE_URL``.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
import zipfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from agno.db.base import SessionType
from agno.db.schemas.memory import UserMemory
from agno.run.agent import RunOutput
from agno.run.base import RunStatus
from agno.session import AgentSession
from click.testing import CliRunner
from igni_cloud.db.admin_cli import db
from igni_cloud.db.rls import AGNO_SCHEMA, ProducerRoles
from igni_cloud.producer import ProducerIncarnation, ProducerRef
from igni_cloud.storage.agno_table_cache import AgnoTableCache
from igni_cloud.storage.attachments import LargeObjectAttachments
from igni_cloud.storage.row_seal import RowSeal, RowsKey, RowsKeyError, SealBroken
from igni_cloud.storage.scoped_agno import ScopedAsyncPostgresDb
from igni_cloud.storage.sealed_columns import SealedRows
from sqlalchemy import JSON, String, Text, create_engine, text

from igni_core.cli.migrate import SchemaMigration
from igni_core.core.db.base import Base
from igni_core.core.db.content import Content, ContentSealing, Sealable
from igni_core.core.db.database import Database
from igni_core.core.db.engine import engines
from igni_core.core.db.locator import StorageLocator
from igni_core.core.db.scope import StorageScope, Tenant, tenancy
from igni_core.core.db.urls import DatabaseUrl
from igni_core.core.layer import layers
from igni_core.core.memory.manager import StorageManager
from igni_core.core.session.client_state import ClientStateStore
from igni_core.core.session.pending_messages import PendingMessageStore
from igni_core.core.session.session_directories import SessionDirectoryStore
from igni_core.core.utils.memory_files import DatabaseMemoryFiles
from tests.storage_backends import ThrowawayPostgres

KEY = bytes(range(64))
OTHER_KEY = bytes(reversed(range(64)))


def _seal(key: bytes = KEY) -> RowSeal:
    return RowSeal(RowsKey(key))


# ── The seal ──────────────────────────────────────────────────────


def test_a_value_opens_only_where_and_with_the_key_it_was_sealed_for():
    seal = _seal()
    sealed = seal.seal_text("queued_messages.text", "deploy on friday")
    assert sealed.startswith(RowSeal.PREFIX) and "friday" not in sealed
    assert seal.open_text("queued_messages.text", sealed) == "deploy on friday"
    assert seal.seal_text("queued_messages.text", "deploy on friday") != sealed, "a fresh nonce"
    with pytest.raises(SealBroken):
        seal.open_text("memory_files.content", sealed)
    with pytest.raises(SealBroken):
        _seal(OTHER_KEY).open_text("queued_messages.text", sealed)
    altered = sealed[:-4] + ("AAAA" if not sealed.endswith("AAAA") else "BBBB")
    with pytest.raises(SealBroken):
        seal.open_text("queued_messages.text", altered)


def test_what_was_written_before_sealing_reads_as_it_is():
    seal = _seal()
    for plain in ("", "{}", "hello", "igni.s0.not-ours"):
        assert seal.open_text("t.c", plain) == plain


def test_a_long_value_is_compressed_before_it_is_sealed():
    seal = _seal()
    long = "the same line again\n" * 2000
    sealed = seal.seal_text("t.c", long)
    assert len(sealed) < len(long) // 4
    assert seal.open_text("t.c", sealed) == long


@pytest.mark.parametrize(
    "size", [0, 1, RowSeal.FRAME - 1, RowSeal.FRAME, RowSeal.FRAME + 1, 3 * RowSeal.FRAME]
)
def test_an_upload_is_sealed_in_frames_and_opened_whole(size: int):
    seal = _seal()
    data = bytes(i % 251 for i in range(size))
    chunks = [data[i : i + 10_000] for i in range(0, len(data), 10_000)] or [b""]
    frames = list(seal.seal_frames("attachments.a1", chunks))
    assert sum(map(len, frames)) == seal.sealed_size(size)
    assert b"".join(seal.open_frames("attachments.a1", frames)) == data


def test_an_uploads_frames_cannot_be_reordered_dropped_or_cut_short():
    seal = _seal()
    frames = list(seal.seal_frames("attachments.a1", [b"x" * (2 * RowSeal.FRAME + 5)]))
    assert len(frames) == 3
    for broken in (
        [frames[1], frames[0], frames[2]],
        frames[:2],
        frames[:1] + frames[2:],
        [*frames, frames[2]],
    ):
        with pytest.raises(SealBroken):
            b"".join(seal.open_frames("attachments.a1", broken))
    with pytest.raises(SealBroken):
        b"".join(seal.open_frames("attachments.a2", frames))


def test_the_rows_key_is_the_file_fleet_writes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    good = tmp_path / "rows.key"
    good.write_text(KEY.hex() + "\n")
    monkeypatch.setenv(RowsKey.ENV, str(good))
    sealed = RowSeal(RowsKey.from_env()).seal_text("t.c", "x")
    assert _seal().open_text("t.c", sealed) == "x"
    for content in ("", "abc", KEY.hex()[:-2], "zz" * 64):
        bad = tmp_path / "bad.key"
        bad.write_text(content)
        with pytest.raises(RowsKeyError):
            RowsKey.from_file(bad)
    with pytest.raises(RowsKeyError):
        RowsKey.from_file(tmp_path / "missing.key")
    monkeypatch.delenv(RowsKey.ENV)
    with pytest.raises(RowsKeyError, match=RowsKey.ENV):
        RowsKey.from_env()


# ── Which columns ─────────────────────────────────────────────────

#: igni's text columns that stay as they are, and why: rows are found,
#: kept apart, keyed or sorted by them. Every other text column holds what
#: someone wrote and must be declared ``SealableText`` or ``SealableString``.
CLEAR = {
    "org": "the scope: row-level security",
    "producer": "the scope: row-level security",
    "project": "the scope (a hash of the folder)",
    "id": "a key",
    "session_id": "a key",
    "run_id": "a key",
    "requirement_id": "a key",
    "tool_call_id": "a key",
    "agent_session_id": "a key",
    "origin": "a filter",
    "status": "a filter",
    "message_id": "a key",
    "interrupted_reason": "an enum",
    "client_id": "a key",
    "key": "a key",
    "name": "a key (a memory file's name)",
    "task_id": "a key",
    "series_id": "a key",
    "permission_mode": "a filter",
    "retry_of": "a key",
    "time_zone": "read by the due time's default",
    "occurrence_id": "a key",
    "outcome": "a filter",
    "mode": "a filter",
    "effective_mode": "a filter",
    "workflow_run_id": "a key",
    "extension_id": "a key",
    "thread": "a key (the service's own)",
    "event_id": "a key",
    "source": "grouped by",
    "kind": "a filter",
    "event_key": "a unique key",
    "created_at": "sorted by (an ISO time)",
    "read_at": "a filter (an ISO time)",
}


def test_statements_on_a_sealable_column_are_cached(recwarn: pytest.WarningsRecorder):
    from sqlalchemy import column, select, table

    from igni_core.core.db.content import SealableString, SealableText

    for kind in (SealableText, SealableString):
        stmt = select(table("t", column("c", kind())))
        assert stmt._generate_cache_key() is not None, kind.__name__
    assert not [w for w in recwarn if "cache_ok" in str(w.message)]


def test_every_text_column_of_igni_is_sealed_or_said_to_be_a_key():
    Content.import_models()
    unmarked = []
    for table in Base.metadata.tables.values():
        for column in table.columns:
            texty = isinstance(column.type, String | Text | JSON)
            if texty and not Content.sealable(column) and column.name not in CLEAR:
                unmarked.append(f"{table.name}.{column.name}")
    assert unmarked == [], "declare them Sealable*, or say here why they stay clear"
    keys_sealed = [
        f"{c.table.name}.{c.name}" for c in Content.columns(Base.metadata) if c.name in CLEAR
    ]
    assert keys_sealed == [], "a key sealed would be found by nothing"
    marked = {f"{c.table.name}.{c.name}" for c in Content.columns(Base.metadata)}
    assert {
        "queued_messages.text",
        "waiting_approvals.requirement",
        "memory_files.content",
    } <= marked
    assert not any(c.endswith((".org", ".producer", ".session_id")) for c in marked)


# ── The cloud opens nothing without the key ───────────────────────


@pytest.fixture
def fresh_sealing() -> Iterator[None]:
    ContentSealing.reset()
    yield
    ContentSealing.reset()


def test_the_cloud_opens_no_database_without_its_rows_key(
    cloud_layer, fresh_sealing, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv(RowsKey.ENV, raising=False)
    tenancy.use(lambda: Tenant(org="acme", producer="person:ada"))
    try:
        locator = StorageLocator(
            database_url="postgresql://nobody@localhost/none", data_dir="/nonexistent"
        )
        with pytest.raises(RowsKeyError, match=RowsKey.ENV):
            locator.scope("/work")
        with pytest.raises(RowsKeyError):
            locator.scope("/work")
        assert Sealable.current() is None
    finally:
        tenancy.use(None)


def test_with_its_key_the_cloud_seals_every_marked_column(
    cloud_layer, fresh_sealing, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    (tmp_path / "rows.key").write_text(KEY.hex())
    monkeypatch.setenv(RowsKey.ENV, str(tmp_path / "rows.key"))
    tenancy.use(lambda: Tenant(org="acme", producer="person:ada"))
    try:
        StorageLocator(
            database_url="postgresql://nobody@localhost/none", data_dir="/nonexistent"
        ).scope("/work")
    finally:
        tenancy.use(None)
    assert isinstance(Sealable.current(), SealedRows)
    assert len(list(Content.columns(Base.metadata))) >= 30


def test_the_desktop_seals_nothing(fresh_sealing):
    assert layers.current().row_seal() is None
    ContentSealing.ensure()
    assert Sealable.current() is None


# ── In the database ───────────────────────────────────────────────


@pytest.fixture(scope="module")
def admin(postgres_url: str) -> Iterator[DatabaseUrl]:
    database = ThrowawayPostgres(postgres_url)
    url = DatabaseUrl.parse(database.create())
    locator = StorageLocator(database_url=url.url, data_dir="/nonexistent")
    for target in SchemaMigration(locator, project=Path("/")).targets():
        SchemaMigration.migrate(target)
    try:
        yield url
    finally:
        database.drop()


@pytest.fixture
def sealed() -> Iterator[SealedRows]:
    rows = SealedRows(_seal())
    Sealable.use(rows)
    yield rows
    Sealable.use(None)


class Life:
    """One producer life: its role, its scope, and what it writes."""

    def __init__(self, admin: DatabaseUrl, membership: str = "m-1") -> None:
        self.org = f"org-{uuid.uuid4().hex[:8]}"
        self.marker = f"secret-{uuid.uuid4().hex[:12]}"
        #: Agno keys runs and learnings by id alone, across every producer.
        self.run_id = f"r-{uuid.uuid4().hex}"
        self.learning_id = f"l-{uuid.uuid4().hex}"
        self.producer = ProducerIncarnation.of(ProducerRef.parse("person:u-ada"), membership)
        self.url = DatabaseUrl.parse(
            ProducerRoles(admin).grant(self.org, self.producer).database_url
        )
        self.scope = StorageScope.for_tenant(
            Tenant(org=self.org, producer=self.producer.stored), project="p1"
        )

    def db(self) -> Database:
        return Database(self.url, scope=self.scope)

    def agno(self) -> ScopedAsyncPostgresDb:
        return ScopedAsyncPostgresDb(
            scope=self.scope,
            tables=AgnoTableCache(),
            db_engine=engines.get_async_engine(self.url),
            session_table=StorageManager.SESSION_TABLE,
            memory_table=StorageManager.MEMORY_TABLE,
            create_schema=False,
        )

    def write(self) -> str:
        m = self.marker
        ClientStateStore(self.db()).set_value("window", "theme", f"{m} theme")
        PendingMessageStore(self.db()).record_received("s1", f"{m} message")
        DatabaseMemoryFiles(self.db()).write("MEMORY.md", f"{m} memory file")
        directories = SessionDirectoryStore(self.db())
        directories.set_dir("s1", f"/work/{m}")
        directories.set_dir("s2", f"/work/{m}")

        async def agno() -> None:
            a = self.agno()
            await a.upsert_session(
                AgentSession(
                    session_id="s1",
                    agent_id="igni",
                    created_at=int(time.time()),
                    session_data={"session_name": f"{m} chat"},
                )
            )
            await a.upsert_run(
                RunOutput(
                    run_id=self.run_id,
                    session_id="s1",
                    agent_id="igni",
                    content=f"{m} answer",
                    status=RunStatus.pending,
                ),
                session_id="s1",
                run_index=0,
            )
            await a.upsert_user_memory(UserMemory(memory=f"{m} likes tea", topics=["drinks"]))
            await a.upsert_learning(
                self.learning_id, "user_profile", {"likes": f"{m} coffee"}, namespace="n"
            )

        asyncio.run(agno())
        return (
            LargeObjectAttachments(self.db()).save("s1", f"{m}.txt", [f"{m} upload".encode()]).ref
        )


def _everything_stored(admin: DatabaseUrl, life: Life) -> str:
    """Every row and upload of the life, as the database holds them (as text)."""
    engine = create_engine(admin.sync)
    try:
        with engine.connect() as c:
            parts: list[str] = []
            for (table,) in c.execute(
                text(
                    "SELECT format('%I.%I', table_schema, table_name) FROM information_schema.tables "
                    "WHERE table_schema IN ('public', :ai) AND table_type = 'BASE TABLE'"
                ),
                {"ai": AGNO_SCHEMA},
            ):
                parts += [str(r) for (r,) in c.execute(text(f"SELECT t::text FROM {table} t"))]  # noqa: S608
            parts += [
                bytes(b).decode("latin-1")
                for (b,) in c.execute(
                    text("SELECT lo_get(oid::oid) FROM attachments WHERE producer = :p"),
                    {"p": life.producer.stored},
                )
            ]
            return "\n".join(parts)
    finally:
        engine.dispose()


def test_nothing_anyone_wrote_is_in_the_database_in_the_clear(admin, sealed):
    life = Life(admin)
    upload = life.write()
    stored = _everything_stored(admin, life)
    assert life.marker not in stored
    assert stored.count(RowSeal.PREFIX) >= 9
    assert life.producer.stored in stored, "the scope stays readable"

    # Read through igni and Agno, all of it is there.
    assert ClientStateStore(life.db()).get_for_client("window").values["theme"].endswith("theme")
    assert [m.text for m in PendingMessageStore(life.db()).list_pending("s1")] == [
        f"{life.marker} message"
    ]
    assert DatabaseMemoryFiles(life.db()).read("MEMORY.md") == f"{life.marker} memory file"
    assert SessionDirectoryStore(life.db()).folders() == [f"/work/{life.marker}"]
    assert (
        b"".join(LargeObjectAttachments(life.db()).open(upload)) == f"{life.marker} upload".encode()
    )

    async def agno() -> None:
        a = life.agno()
        session = await a.get_session("s1", SessionType.AGENT)
        assert session is not None and session.session_data["session_name"] == f"{life.marker} chat"
        assert session.runs and session.runs[0].content == f"{life.marker} answer"
        assert (await a.get_run(life.run_id)).content == f"{life.marker} answer"  # type: ignore[union-attr]
        memories = await a.get_user_memories()
        assert [m.memory for m in memories] == [f"{life.marker} likes tea"]  # type: ignore[union-attr]

    asyncio.run(agno())


def test_what_agno_did_inside_the_database_is_done_here(admin, sealed):
    life = Life(admin)
    life.write()

    async def agno() -> None:
        a = life.agno()
        renamed = await a.rename_session("s1", SessionType.AGENT, "renamed")
        assert renamed is not None and renamed.session_data["session_name"] == "renamed"  # type: ignore[union-attr]
        again = await life.agno().get_session("s1", SessionType.AGENT)
        assert again.session_data["session_name"] == "renamed"  # type: ignore[union-attr]

        assert await a.cancel_pending_run(life.run_id, session_id="s1", reason="stopped") is True
        run = await a.get_run(life.run_id)
        assert run.status == RunStatus.cancelled and run.content == f"{life.marker} answer"  # type: ignore[union-attr]
        assert await a.cancel_pending_run(life.run_id, session_id="s1", reason="again") is False

        assert await a.get_all_memory_topics() == ["drinks"]
        assert len(await a.get_user_memories(topics=["drinks"])) == 1
        assert await a.get_user_memories(topics=["food"]) == []
        assert len(await a.get_user_memories(search_content="LIKES TEA")) == 1
        page, total = await a.get_user_memories(
            search_content="tea", limit=1, page=1, deserialize=False
        )  # type: ignore[misc]
        assert total == 1 and len(page) == 1

        found = await a.search_learnings("coffee", namespace="n")
        assert [f["learning_id"] for f in found] == [life.learning_id]
        assert await a.search_learnings("tea", namespace="n") == []
        with pytest.raises(ValueError, match="sealed"):
            await a.get_sessions(session_name="renamed")

    asyncio.run(agno())
    assert life.marker not in _everything_stored(admin, life)
    assert "renamed" not in _everything_stored(admin, life)


def test_without_the_key_the_rows_are_unreadable(admin, sealed):
    life = Life(admin)
    upload = life.write()
    Sealable.use(SealedRows(_seal(OTHER_KEY)))
    try:
        with pytest.raises(SealBroken):
            PendingMessageStore(life.db()).list_pending("s1")
        with pytest.raises(SealBroken):
            DatabaseMemoryFiles(life.db()).read("MEMORY.md")
        with pytest.raises(SealBroken):
            b"".join(LargeObjectAttachments(life.db()).open(upload))
    finally:
        Sealable.use(sealed)


def test_a_row_written_before_sealing_reads_and_is_sealed_when_written_again(admin):
    life = Life(admin)
    store = PendingMessageStore(life.db())
    DatabaseMemoryFiles(life.db()).write("MEMORY.md", f"{life.marker} before")
    Sealable.use(SealedRows(_seal()))
    try:
        files = DatabaseMemoryFiles(life.db())
        assert files.read("MEMORY.md") == f"{life.marker} before"
        files.write("MEMORY.md", f"{life.marker} after")
        assert files.read("MEMORY.md") == f"{life.marker} after"
        assert store.list_pending("s1") == []
    finally:
        Sealable.use(None)
    assert life.marker not in _everything_stored(admin, life)


def test_an_export_opens_the_rows_with_the_key_and_refuses_without_it(
    admin, sealed, tmp_path: Path
):
    life = Life(admin)
    life.write()
    key_file = tmp_path / "rows.key"
    key_file.write_text(KEY.hex() + "\n")
    base = [
        "export-producer",
        *("--org", life.org, "--producer", "person:u-ada", "--incarnation", "m-1"),
        "--database-url",
        admin.url,
    ]

    refused = CliRunner().invoke(db, [*base, "--out", str(tmp_path / "none.zip")])
    assert refused.exit_code != 0 and "--rows-key-file" in refused.output
    assert not (tmp_path / "none.zip").exists()

    wrong = tmp_path / "wrong.key"
    wrong.write_text(OTHER_KEY.hex())
    result = CliRunner().invoke(
        db, [*base, "--out", str(tmp_path / "w.zip"), "--rows-key-file", str(wrong)]
    )
    assert result.exit_code != 0 and "does not open" in result.output

    out = tmp_path / "ada.zip"
    result = CliRunner().invoke(db, [*base, "--out", str(out), "--rows-key-file", str(key_file)])
    assert result.exit_code == 0, result.output
    manifest = json.loads(result.output)
    assert manifest["opened"] >= 9
    with zipfile.ZipFile(out) as archive:
        everything = b"".join(archive.read(n) for n in archive.namelist()).decode()
        files = [n for n in archive.namelist() if n.startswith("attachments/")]
        assert [archive.read(n) for n in files] == [f"{life.marker} upload".encode()]
        assert files[0].endswith(f"/{life.marker}.txt")
    assert RowSeal.PREFIX not in everything
    for written in ("theme", "message", "memory file", "chat", "answer", "likes tea", "coffee"):
        assert f"{life.marker} {written}" in everything, written
