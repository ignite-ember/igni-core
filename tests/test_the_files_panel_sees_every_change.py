"""The files panel follows the project: whoever adds, removes or renames a file or folder.

The index stamps every folder it shows and re-lists only when one moved; the
watcher looks once a second while a window is connected and pushes
``files_changed``, so a folder made in the terminal shows within the second.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from igni_core.backend.file_completion_service import FileCompletionService
from igni_core.backend.project_files_watcher import ProjectFilesWatcher
from igni_core.backend.push_bridge import PushNotificationBridge
from igni_core.backend.push_payloads import PUSH_PAYLOADS
from igni_core.backend.rpc_router import RpcRouter
from igni_core.core.utils import file_index as file_index_module
from igni_core.core.utils.file_index import FileIndex
from igni_core.extensions.host.workspace_scope import WorkspaceScope
from igni_core.extensions.permissions import WorkspaceAccess
from igni_core.protocol.rpc import RpcMethod
from igni_core.protocol.schemas.enums import PushChannel
from tests.host_model_helpers import manifest


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=root,
        capture_output=True,
        check=True,
    )


def _age(root: Path) -> None:
    """Date every folder a minute back, so a change now is a new mtime."""
    for dirpath, _, _ in os.walk(root):
        os.utime(dirpath, (0, os.stat(dirpath).st_mtime - 60))


def _settled(root: Path) -> FileIndex:
    _age(root)
    index = FileIndex(root)
    index.refresh_sync()
    return index


@pytest.fixture
def walked(tmp_path: Path) -> Path:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("")
    (tmp_path / "README.md").write_text("")
    return tmp_path


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q")
    (tmp_path / ".gitignore").write_text("*.log\nnode_modules/\n")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("")
    (tmp_path / "README.md").write_text("")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "init")
    return tmp_path


class TestTheIndexNoticesAChange:
    @pytest.mark.parametrize("project", ["walked", "repo"])
    def test_a_folder_made_in_the_terminal_is_listed(self, project, request):
        root: Path = request.getfixturevalue(project)
        index = _settled(root)

        (root / "made").mkdir()

        assert index.refresh_if_stale_sync() is True
        assert index.empty_dirs == ["made"]

    @pytest.mark.parametrize("project", ["walked", "repo"])
    def test_a_file_written_deep_inside_is_listed(self, project, request):
        root: Path = request.getfixturevalue(project)
        index = _settled(root)

        (root / "src" / "new.py").write_text("")

        assert index.refresh_if_stale_sync() is True
        assert "src/new.py" in index.match("")

    @pytest.mark.parametrize("project", ["walked", "repo"])
    def test_a_deleted_file_leaves_the_list(self, project, request):
        root: Path = request.getfixturevalue(project)
        index = _settled(root)

        (root / "src" / "app.py").unlink()

        assert index.refresh_if_stale_sync() is True
        assert "src/app.py" not in index.match("")
        assert index.empty_dirs == ["src"]

    @pytest.mark.parametrize("project", ["walked", "repo"])
    def test_a_renamed_folder_moves_in_the_list(self, project, request):
        root: Path = request.getfixturevalue(project)
        index = _settled(root)

        (root / "src").rename(root / "lib")

        assert index.refresh_if_stale_sync() is True
        assert "lib/app.py" in index.match("")
        assert "src/app.py" not in index.match("")

    def test_nested_empty_folders_are_each_listed(self, repo):
        index = _settled(repo)

        (repo / "a" / "b" / "c").mkdir(parents=True)

        assert index.refresh_if_stale_sync() is True
        assert index.empty_dirs == ["a", "a/b", "a/b/c"]

    def test_an_ignored_file_moves_a_folder_but_not_the_list(self, repo):
        index = _settled(repo)

        (repo / "debug.log").write_text("")

        assert index.refresh_if_stale_sync() is False
        assert "debug.log" not in index.match("")

    def test_an_ignored_folder_is_not_an_empty_one(self, repo):
        index = _settled(repo)

        (repo / "node_modules" / "pkg").mkdir(parents=True)
        (repo / "node_modules" / "pkg" / "index.js").write_text("")

        index.refresh_if_stale_sync()
        assert index.empty_dirs == []
        assert not any("node_modules" in path for path in index.match(""))

    def test_nothing_changed_lists_nothing_again(self, walked, monkeypatch):
        index = _settled(walked)
        listings: list[Path] = []
        monkeypatch.setattr(
            file_index_module, "_list", lambda root: listings.append(root) or ([], [])
        )

        assert index.refresh_if_stale_sync() is False
        assert listings == []

    def test_a_folder_that_moved_during_the_listing_is_listed_once_more(self, walked):
        index = FileIndex(walked)
        index.refresh_sync()

        assert index.stale_sync() is True
        index.refresh_sync()
        assert index.stale_sync() is False

    def test_a_walked_folder_skips_what_the_walk_ignores(self, walked):
        index = _settled(walked)

        (walked / "node_modules").mkdir()
        (walked / "__pycache__").mkdir()

        index.refresh_if_stale_sync()
        assert index.empty_dirs == []


class TestTheCompletion:
    async def test_an_empty_query_carries_the_empty_folders(self, walked):
        (walked / "made").mkdir()
        service = FileCompletionService(walked)

        listed = await service.complete("", limit=50)
        typed = await service.complete("app", limit=50)

        assert listed.directories == ["made"]
        assert typed.directories == []

    async def test_a_folder_made_after_the_first_call_is_in_the_next(self, walked):
        service = FileCompletionService(walked)
        _age(walked)
        await service.complete("", limit=50)

        (walked / "made").mkdir()
        again = await service.complete("", limit=50)

        assert again.directories == ["made"]

    async def test_a_grant_cuts_the_folders_too(self, tmp_path):
        access = WorkspaceAccess(manifest("acme.x", workspace="read", workspacePaths=["src/*"]))
        scope = WorkspaceScope(tmp_path, access, "acme.x")
        found = {"matches": ["src/a.py", "top.py"], "total": 2, "directories": ["src/e", "e"]}

        cut = scope.visible_completions(found)

        assert cut["matches"] == ["src/a.py"]
        assert cut["directories"] == ["src/e"]


class TestTheWatcher:
    async def test_a_change_tells_the_windows_once(self, walked):
        index = _settled(walked)
        told: list[bool] = []
        watcher = ProjectFilesWatcher(
            index=index, on_change=lambda: told.append(True), watched=lambda: True
        )

        (walked / "made").mkdir()

        assert await watcher.poll_once() is True
        assert await watcher.poll_once() is False
        assert told == [True]

    async def test_a_folder_made_shows_within_two_seconds(self, walked):
        service = FileCompletionService(
            walked, on_change=(told := asyncio.Event()).set, watched=lambda: True
        )
        _age(walked)
        await service.complete("", limit=50)
        await asyncio.sleep(0)

        (walked / "made").mkdir()
        await asyncio.wait_for(told.wait(), timeout=2.0)
        await service.close()

        listed = await service.complete("", limit=50)
        assert listed.directories == ["made"]

    async def test_nobody_connected_means_no_look(self, walked, monkeypatch):
        index = _settled(walked)
        looks: list[bool] = []
        monkeypatch.setattr(index, "refresh_if_stale", lambda: looks.append(True))
        watcher = ProjectFilesWatcher(
            index=index, on_change=lambda: None, watched=lambda: False, interval_seconds=0.01
        )
        monkeypatch.setattr(ProjectFilesWatcher, "IDLE_INTERVAL_SECONDS", 0.01)

        watcher.start()
        await asyncio.sleep(0.1)
        await watcher.stop()

        assert looks == []
        assert not watcher.running

    def test_a_slow_look_spaces_the_looks_out(self, walked):
        watcher = ProjectFilesWatcher(
            index=FileIndex(walked), on_change=lambda: None, watched=lambda: True
        )
        watcher._look_seconds = 0.5

        assert watcher._next_sleep() == pytest.approx(5.0)

    async def test_a_service_without_a_listener_watches_nothing(self, walked):
        service = FileCompletionService(walked)

        await service.complete("", limit=5)

        assert service._watcher is None
        await service.close()


class TestTheWiring:
    async def test_the_router_pushes_files_changed_and_stops_on_close(self, walked):
        push = MagicMock()
        push.has_windows.return_value = True
        backend = MagicMock()
        backend.project_dir = walked
        router = RpcRouter(backend=backend, login=MagicMock(), push=push)
        table = router.build_table()
        _age(walked)
        await table[RpcMethod.COMPLETE_FILES]({"query": ""})
        watcher = router._file_completion._watcher

        (walked / "made").mkdir()
        assert await watcher.poll_once() is True
        push.files_changed.assert_called_once_with()

        await router.close()
        assert not watcher.running

    async def test_the_bridge_sends_files_changed(self):
        sent: list = []

        class _Transport:
            async def send(self, message):
                sent.append(message)

            client_count = 0

        bridge = PushNotificationBridge(
            transport=_Transport(), loop=asyncio.get_running_loop(), queue=[]
        )

        bridge.files_changed()
        for _ in range(5):
            await asyncio.sleep(0)

        assert [m.channel for m in sent] == [PushChannel.FILES_CHANGED]
        assert bridge.has_windows() is False

    def test_the_channel_has_its_payload(self):
        assert PushChannel("files_changed") is PushChannel.FILES_CHANGED
        assert PushChannel.FILES_CHANGED in PUSH_PAYLOADS
