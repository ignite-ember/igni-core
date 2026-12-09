"""The session list keeps every folder after the window switches folder.

Each folder keeps its chats in its own store, and ``list_sessions`` is
answered by the session the window is bound to. A window that switched
to a new folder listed only that folder's chats, so the sidebar lost
every other folder and its sessions. The list now adds the chats of
every other folder the global session → folder registry knows.

Pinned, against real SQLite stores under ``tmp_path``:

* a session in a new folder lists the other folders' chats, each with
  its folder;
* the session's own folder is not listed twice;
* a folder that is gone, or never stored a chat, adds nothing, and no
  store is made for it;
* the registry names its folders most recently used first;
* a listing that fails leaves the session's own chats.
"""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from agno.session import AgentSession
from sqlalchemy import update

from igni_core.backend.global_stores import GlobalStores
from igni_core.backend.server_sessions import SessionsController
from igni_core.core.config.settings import Settings
from igni_core.core.db.locator import StorageLocator
from igni_core.core.memory.manager import StorageManager
from igni_core.core.paths import MAIN_AGENT_IDS
from igni_core.core.session.persistence.listing import SessionListing
from igni_core.core.session.session_directories import SessionDirectoryModel


def _settings(tmp_path: Path) -> Settings:
    return Settings(storage={"data_dir": str(tmp_path / "data")})


async def _chat(settings: Settings, stores: GlobalStores, folder: Path, session_id: str) -> None:
    """A chat stored in ``folder``'s own store, recorded as that folder's."""
    folder.mkdir(parents=True, exist_ok=True)
    now = int(time.time())
    db = StorageManager.build_db(settings, project_dir=folder)
    await db.upsert_session(
        AgentSession(
            session_id=session_id,
            agent_id=sorted(MAIN_AGENT_IDS)[0],
            session_data={"session_name": session_id},
            created_at=now,
            updated_at=now,
        ),
        deserialize=True,
    )
    stores.session_directories.set_dir(session_id, folder)


def _controller(settings: Settings, stores: GlobalStores, folder: Path) -> SessionsController:
    """The sessions controller of a session bound to ``folder``."""
    own = SessionListing(StorageManager.build_db(settings, project_dir=folder))

    async def list_sessions(limit: int | None = None):
        return (await own.list_sessions(limit=limit)).value

    session = SimpleNamespace(
        project_dir=folder, persistence=SimpleNamespace(list_sessions=list_sessions)
    )
    return SessionsController(
        session=session,  # type: ignore[arg-type]
        chat_history_provider=AsyncMock(return_value=[]),
        session_dir_lookup=stores.directory_of,
        other_folder_sessions=stores.other_folder_sessions,
    )


async def test_a_session_in_a_new_folder_lists_every_other_folder_s_chats(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    stores = GlobalStores(settings)
    first, second, new = tmp_path / "first", tmp_path / "second", tmp_path / "new"
    await _chat(settings, stores, first, "a-1")
    await _chat(settings, stores, first, "a-2")
    await _chat(settings, stores, second, "b-1")
    await _chat(settings, stores, new, "n-1")

    listed = await _controller(settings, stores, new).list_sessions()

    folders = {e.session_id: e.project_dir for e in listed.sessions}
    assert folders == {
        "n-1": str(new),
        "a-1": str(first),
        "a-2": str(first),
        "b-1": str(second),
    }


async def test_the_session_s_own_folder_is_listed_once(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    stores = GlobalStores(settings)
    await _chat(settings, stores, tmp_path / "own", "o-1")
    await _chat(settings, stores, tmp_path / "other", "x-1")

    listed = await _controller(settings, stores, tmp_path / "own").list_sessions()

    ids = [e.session_id for e in listed.sessions]
    assert sorted(ids) == ["o-1", "x-1"]


async def test_a_gone_folder_or_one_without_chats_adds_nothing(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    stores = GlobalStores(settings)
    own, gone, empty = tmp_path / "own", tmp_path / "gone", tmp_path / "empty"
    await _chat(settings, stores, own, "o-1")
    await _chat(settings, stores, gone, "g-1")
    gone.rename(tmp_path / "moved")
    empty.mkdir()
    stores.session_directories.set_dir("e-1", empty)

    listed = await _controller(settings, stores, own).list_sessions()

    assert [e.session_id for e in listed.sessions] == ["o-1"]
    locator = StorageLocator.from_settings(settings)
    store = locator.project_url(empty).file
    assert store is not None and not store.exists()


def test_the_registry_names_its_folders_most_recently_used_first(tmp_path: Path) -> None:
    directories = GlobalStores(_settings(tmp_path)).session_directories
    directories.set_dir("s-1", "/old")
    directories.set_dir("s-2", "/new")
    directories.set_dir("s-3", "/old")
    with directories._db.sync_session() as session, session.begin():
        session.execute(
            update(SessionDirectoryModel)
            .where(SessionDirectoryModel.project_dir == "/new")
            .values(updated_at=int(time.time()) + 60)
        )

    assert directories.folders() == ["/new", "/old"]


async def test_a_failing_listing_leaves_the_session_s_own_chats(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    stores = GlobalStores(settings)
    await _chat(settings, stores, tmp_path / "own", "o-1")
    controller = _controller(settings, stores, tmp_path / "own")
    controller._other_folder_sessions = AsyncMock(side_effect=RuntimeError("store gone"))

    listed = await controller.list_sessions()

    assert [e.session_id for e in listed.sessions] == ["o-1"]
