"""Each chat a window shows has its own workspace: its open files, file tree and terminal tab.

The window's model keeps the workspace per session, as it keeps the
draft: switching the window to another chat shows that chat's (an empty
one for a chat that never had any), switching back shows what was left
there, and it lasts in the client-state store across igni restarting.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from igni_core.core.session.client_state import ClientStateStore
from igni_core.extensions.host.definition import HOST_SCHEMA
from igni_core.extensions.host.types import SchemaTypes
from igni_core.extensions.host.window_errors import WindowModelError
from igni_core.extensions.host.windows import Windows
from tests.host_model_helpers import HostRig

EMPTY = {"files": [], "active_file": None, "folder": "", "terminal": None}


def _windows(db: Path, pushed: list[Any] | None = None) -> Windows:
    def push(change: Any) -> None:
        if pushed is not None:
            pushed.append(change)

    return Windows(ClientStateStore(db), types=SchemaTypes(HOST_SCHEMA), push=push)


@pytest.fixture
def windows(tmp_path: Path) -> Windows:
    return _windows(tmp_path / "client_state.db")


def _workspace(windows: Windows, window: str = "w") -> dict[str, Any]:
    return windows.get(window, "workspace").model_dump()


def test_each_chat_shows_its_own_files_and_terminal(windows: Windows) -> None:
    windows.write("w", "session", "chat-a")
    windows.write(
        "w",
        "workspace",
        {
            "files": ["src/app.py", "README.md"],
            "active_file": "README.md",
            "folder": "src/",
            "terminal": "term-a1",
        },
    )

    windows.write("w", "session", "chat-b")
    assert _workspace(windows) == EMPTY
    windows.write("w", "workspace", {"files": ["docs/b.md"], "active_file": "docs/b.md"})

    windows.write("w", "session", "chat-a")
    assert _workspace(windows) == {
        "files": ["src/app.py", "README.md"],
        "active_file": "README.md",
        "folder": "src/",
        "terminal": "term-a1",
    }
    windows.write("w", "session", "chat-b")
    assert _workspace(windows)["files"] == ["docs/b.md"]


def test_a_new_chat_starts_empty(windows: Windows) -> None:
    windows.write("w", "session", "chat-a")
    windows.write("w", "workspace", {"files": ["a.py"], "active_file": "a.py"})

    windows.write("w", "session", "brand-new")

    assert _workspace(windows) == EMPTY


def test_the_workspace_lasts_across_igni_restarting(tmp_path: Path) -> None:
    db = tmp_path / "client_state.db"
    first = _windows(db)
    first.write("w", "session", "chat-a")
    first.write("w", "workspace", {"files": ["a.py"], "active_file": "a.py", "terminal": "t1"})

    again = _windows(db)

    assert _workspace(again)["files"] == ["a.py"]
    assert _workspace(again)["terminal"] == "t1"


def test_two_windows_on_one_chat_each_keep_their_own(windows: Windows) -> None:
    windows.write("w1", "session", "chat-a")
    windows.write("w2", "session", "chat-a")
    windows.write("w1", "workspace", {"files": ["one.py"]})

    assert _workspace(windows, "w2") == EMPTY


def test_switching_chat_tells_the_window_the_workspace_it_now_shows(tmp_path: Path) -> None:
    pushed: list[Any] = []
    windows = _windows(tmp_path / "client_state.db", pushed)
    windows.write("w", "session", "chat-a")
    windows.write("w", "workspace", {"files": ["a.py"]})
    seen: list[Any] = []
    windows.on_change(lambda change: seen.append(change))

    windows.write("w", "session", "chat-b", token="tk")

    told = [(c.field, c.token) for c in seen]
    assert told == [("session", "tk"), ("composer", "tk"), ("workspace", "tk")]
    assert seen[-1].value.model_dump() == EMPTY


def test_a_workspace_is_tidied_as_it_is_kept(windows: Windows) -> None:
    windows.write("w", "session", "chat-a")
    many = [f"f{i}.py" for i in range(70)]

    windows.write(
        "w", "workspace", {"files": [*many, "f1.py", ""], "active_file": "gone.py", "folder": None}
    )

    kept = _workspace(windows)
    assert kept["files"] == many[-64:]
    assert kept["active_file"] is None
    assert kept["folder"] == ""


def test_a_window_with_no_chat_has_no_workspace_to_write(windows: Windows) -> None:
    with pytest.raises(WindowModelError, match="shows no session yet: no workspace to write"):
        windows.write("w", "workspace", {"files": ["a.py"]})
    assert _workspace(windows) == EMPTY


def test_a_workspace_of_the_wrong_shape_is_refused(windows: Windows) -> None:
    windows.write("w", "session", "chat-a")
    with pytest.raises(WindowModelError, match=r"^workspace: expected Workspace: "):
        windows.write("w", "workspace", {"files": "a.py"})


async def test_an_extension_reads_and_writes_it_and_hears_it_change(tmp_path: Path) -> None:
    rig = await HostRig(tmp_path).start()
    try:
        ext = rig.install(host=["ui"])
        await rig.window("w-1", session="chat-a")
        await rig.window_writes("w-1", "workspace", {"files": ["a.py"], "active_file": "a.py"})

        read = await rig.ask(ext, "get", "ui.workspace")
        assert read.ok, read.error
        assert read.result["files"] == ["a.py"]
        written = await rig.ask(ext, "set", "ui.workspace", to={"files": ["b.py"]})
        assert written.ok, written.error

        pushed = await rig.window_pushes("w-1")
        assert pushed[-1]["field"] == "workspace"
        assert pushed[-1]["value"]["files"] == ["b.py"]
    finally:
        await rig.stop()
