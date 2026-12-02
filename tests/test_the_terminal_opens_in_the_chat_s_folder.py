"""A window's terminal opens in the folder of the session it shows.

The window stamps its calls with its session; the folder is the one that
session was attached to, as the pool records it. A window with no session,
a session igni has no folder for, or one whose folder is gone, opens in
the folder igni was launched in.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

from igni_core.backend.pool_directories import PoolDirectories
from igni_core.backend.schemas_pool import AttachRefused, ProjectDirs
from igni_core.core.session.session_directories import SessionDirectoryStore
from igni_core.protocol.rpc import RpcMethod
from tests.terminal_helpers import Rig, ScriptedSpawn, calm_bash


@pytest.fixture
def launch(tmp_path: Path) -> Path:
    folder = tmp_path / "workspace"
    folder.mkdir()
    return folder


@pytest.fixture
def directories(tmp_path: Path, launch: Path) -> PoolDirectories:
    store = SessionDirectoryStore(tmp_path / "sessions.db")
    return PoolDirectories(store, ProjectDirs(project_dir=launch))


@pytest.fixture
def elsewhere(tmp_path: Path) -> Path:
    folder = tmp_path / "other-repo"
    folder.mkdir()
    return folder.resolve()


@pytest.fixture
def spawn() -> ScriptedSpawn:
    return ScriptedSpawn()


@pytest.fixture
async def rig(launch: Path, spawn: ScriptedSpawn, directories: PoolDirectories):
    rig = Rig(launch, spawn=spawn, folder=directories.dir_for)
    yield rig
    await rig.terminals.close_all()


def _attach(directories: PoolDirectories, folder: Path) -> str:
    claimed = directories.claim("", str(folder))
    assert not isinstance(claimed, AttachRefused)
    return claimed


async def _open(rig: Rig, session: str) -> dict[str, object]:
    response = await rig.call(RpcMethod.TERMINAL_OPEN, {"cols": 80, "rows": 24}, session=session)
    assert response.error is None, response.error
    assert isinstance(response.result, dict)
    return response.result


async def test_a_window_attached_to_another_folder_opens_its_terminal_there(
    rig, spawn, directories, elsewhere
):
    session = _attach(directories, elsewhere)

    result = await _open(rig, session)

    assert spawn.made[0].cwd == elsewhere
    assert result["cwd"] == str(elsewhere)


async def test_a_window_with_no_session_opens_in_the_launch_folder(rig, spawn, launch):
    result = await _open(rig, "")

    assert spawn.made[0].cwd == launch
    assert result["cwd"] == str(launch)


async def test_a_session_igni_has_no_folder_for_opens_in_the_launch_folder(rig, spawn, launch):
    result = await _open(rig, "never-attached")

    assert spawn.made[0].cwd == launch
    assert result["cwd"] == str(launch)


async def test_a_session_whose_folder_is_gone_opens_in_the_launch_folder(
    rig, spawn, directories, elsewhere, launch
):
    session = _attach(directories, elsewhere)
    shutil.rmtree(elsewhere)

    result = await _open(rig, session)

    assert spawn.made[0].cwd == launch
    assert result["cwd"] == str(launch)


async def test_two_windows_each_get_the_folder_of_their_own_session(
    rig, spawn, directories, elsewhere, launch
):
    session = _attach(directories, elsewhere)

    await _open(rig, session)
    await rig.call(RpcMethod.TERMINAL_OPEN, {"cols": 80, "rows": 24}, client="window-2")

    assert [pty.cwd for pty in spawn.made] == [elsewhere, launch]


@pytest.mark.skipif(sys.platform == "win32", reason="a POSIX PTY")
async def test_a_real_shell_starts_in_the_session_s_folder(
    tmp_path, monkeypatch, launch, directories, elsewhere
):
    calm_bash(tmp_path / "home", monkeypatch)
    rig = Rig(launch, folder=directories.dir_for)
    try:
        session = _attach(directories, elsewhere)
        result = await _open(rig, session)
        terminal_id = str(result["terminal_id"])
        await rig.type(terminal_id, 'printf "W%sERE=%s\\n" H "$(pwd -P)"\r', session=session)
        output = await rig.wire.wait_for_output(terminal_id, "WHERE=/")
        assert f"WHERE={elsewhere}" in output
    finally:
        await rig.terminals.close_all()
