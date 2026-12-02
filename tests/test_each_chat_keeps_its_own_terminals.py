"""Each chat keeps its own terminals, running while the window shows another.

A terminal is opened for the chat the window names on the call and is
listed for that chat alone. It runs on while the window shows another
chat or its connection drops; a window coming back lists the chat's
terminals and reattaches, getting what each printed meanwhile (a bounded
scrollback) and the output from then on. Closing one ends it; deleting
the chat ends all of its own. Each starts in its chat's folder.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

from igni_core.backend.pool_directories import PoolDirectories
from igni_core.backend.schemas_pool import AttachRefused, ProjectDirs
from igni_core.backend.terminal.scrollback import TerminalScrollback
from igni_core.core.session.session_directories import SessionDirectoryStore
from igni_core.protocol.rpc import RpcMethod
from igni_core.protocol.schemas.rpc import RpcErrorCode
from tests.terminal_helpers import Rig, ScriptedSpawn, alive, calm_bash, wait_until

real_shell = pytest.mark.skipif(sys.platform == "win32", reason="a POSIX PTY")


@pytest.fixture
def spawn() -> ScriptedSpawn:
    return ScriptedSpawn()


@pytest.fixture
async def rig(tmp_path: Path, spawn: ScriptedSpawn):
    rig = Rig(tmp_path, spawn=spawn)
    yield rig
    await rig.terminals.close_all()


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    calm_bash(tmp_path / "home", monkeypatch)
    folder = tmp_path / "project"
    folder.mkdir()
    return folder


@pytest.fixture
async def shells(project: Path):
    rig = Rig(project)
    yield rig
    await rig.terminals.close_all()


def _pid(output: str) -> int:
    match = re.search(r"SHELL=(\d+)", output)
    assert match, output
    return int(match.group(1))


async def _shell_pid(rig: Rig, terminal_id: str, session: str) -> int:
    await rig.type(terminal_id, 'echo "SH""ELL=$$"\r', session=session)
    return _pid(await rig.wire.wait_for_output(terminal_id, "SHELL="))


# ── listed per chat ────────────────────────────────────────────────


async def test_terminals_are_listed_for_their_chat_alone(rig):
    a1 = await rig.open(session="chat-a")
    b1 = await rig.open(session="chat-b")
    a2 = await rig.open(session="chat-a")

    assert await rig.listed(session="chat-a") == [a1, a2]
    assert await rig.listed(session="chat-b") == [b1]
    assert await rig.listed(session="new-chat") == []
    # Any window showing the chat lists the same.
    assert await rig.listed(client="window-2", session="chat-a") == [a1, a2]


async def test_the_list_says_each_terminal_s_shell_and_folder(rig, tmp_path):
    await rig.open(session="chat-a")

    response = await rig.call(RpcMethod.TERMINAL_LIST, {}, session="chat-a")

    (listed,) = response.result["terminals"]
    assert set(listed) == {"terminal_id", "shell", "cwd"}
    assert (listed["shell"], listed["cwd"]) == ("/bin/scripted", str(tmp_path))


# ── it runs on while another chat is shown ─────────────────────────


@real_shell
async def test_a_terminal_keeps_running_while_the_window_shows_another_chat(shells):
    first = await shells.open(session="chat-a")
    first_pid = await _shell_pid(shells, first, "chat-a")
    await shells.type(first, "sleep 0.3; printf 'LA%sER\\n' T\r", session="chat-a")

    # The window moves to another chat and opens a terminal there.
    second = await shells.open(session="chat-b")
    await _shell_pid(shells, second, "chat-b")

    output = await shells.wire.wait_for_output(first, "LATER")
    assert alive(first_pid)
    assert "LATER" not in shells.wire.output(second)
    assert shells.wire.pushes("terminal_exited") == []
    assert shells.terminals.count("chat-a") == shells.terminals.count("chat-b") == 1
    assert output.count("LATER") == 1


@real_shell
async def test_a_terminal_outlives_the_connection_that_opened_it(shells):
    terminal_id = await shells.open(client="window-1", session="chat-a")
    pid = await _shell_pid(shells, terminal_id, "chat-a")

    shells.terminals.connection_watcher("detached", "window-1")
    await shells.call(
        RpcMethod.TERMINAL_INPUT,
        {"terminal_id": terminal_id, "data": "printf 'AW%sY\\n' A\r"},
        client="window-2",
        session="chat-a",
    )
    attached = await shells.attach(terminal_id, client="window-2", session="chat-a")

    await wait_until(lambda: "AWAY" in attached["scrollback"] or "AWAY" in _to("window-2", shells))
    assert alive(pid)
    assert shells.terminals.count("chat-a") == 1
    assert shells.wire.pushes("terminal_exited", terminal_id) == []


def _to(client: str, rig: Rig) -> str:
    return "".join(
        str(p.payload["data"]) for p in rig.wire.pushes("terminal_output") if p.to_client == client
    )


# ── reattaching replays ────────────────────────────────────────────


@real_shell
async def test_reattaching_replays_the_scrollback_and_then_streams(shells):
    terminal_id = await shells.open(client="window-1", session="chat-a")
    await shells.type(terminal_id, "printf 'BE%sRE\\n' FO\r", session="chat-a")
    await shells.wire.wait_for_output(terminal_id, "BEFORE")
    shells.terminals.connection_watcher("detached", "window-1")
    await shells.type(
        terminal_id, "printf 'MEAN%sILE\\n' WH\r", client="window-2", session="chat-a"
    )
    await wait_until(lambda: "MEANWHILE" in shells.terminals.get("chat-a", terminal_id).printed())

    attached = await shells.attach(terminal_id, client="window-3", session="chat-a")
    await shells.type(terminal_id, "printf 'AF%sER\\n' T\r", client="window-3", session="chat-a")
    await wait_until(lambda: "AFTER" in _to("window-3", shells))

    assert attached["terminal_id"] == terminal_id
    assert attached["shell"] == "/bin/bash"
    assert "BEFORE" in attached["scrollback"] and "MEANWHILE" in attached["scrollback"]
    assert "AFTER" not in attached["scrollback"]
    assert "BEFORE" not in _to("window-3", shells)
    # The window that went away is told nothing more.
    assert "MEANWHILE" not in _to("window-1", shells)


async def test_nothing_is_lost_or_doubled_between_the_replay_and_the_pushes(rig, spawn):
    terminal_id = await rig.open(client="window-1")
    pty = spawn.made[0]
    pty.prints(b"one ")
    await rig.wire.wait_for_output(terminal_id, "one ")

    pty.prints(b"two ")
    attached = await rig.attach(terminal_id, client="window-2")
    pty.prints(b"three ")
    await wait_until(lambda: "three" in _to("window-2", rig))

    assert attached["scrollback"] + _to("window-2", rig) == "one two three "
    assert _to("window-1", rig) == "one two three "


async def test_each_window_watching_gets_the_output_once(rig, spawn):
    terminal_id = await rig.open(client="window-1")
    await rig.attach(terminal_id, client="window-2")
    await rig.attach(terminal_id, client="window-2")

    spawn.made[0].prints(b"hello")
    await wait_until(lambda: _to("window-2", rig) == "hello")

    assert [p.to_client for p in rig.wire.pushes("terminal_output", terminal_id)] in (
        ["window-1", "window-2"],
        ["window-2", "window-1"],
    )


async def test_reattaching_needs_a_connection_and_a_running_terminal(rig):
    terminal_id = await rig.open()

    no_window = await rig.call(RpcMethod.TERMINAL_ATTACH, {"terminal_id": terminal_id}, client="")
    unknown = await rig.call(RpcMethod.TERMINAL_ATTACH, {"terminal_id": "term-nope"})

    assert no_window.code is RpcErrorCode.UNAVAILABLE
    assert unknown.code is RpcErrorCode.NOT_FOUND
    assert unknown.error == "terminal_attach: no terminal 'term-nope' is open in this chat"


def test_the_scrollback_keeps_the_most_recent_output_from_a_whole_line():
    kept = TerminalScrollback(limit=20)
    kept.add("first line\n")
    kept.add("second line\nthird")

    assert kept.text() == "second line\nthird"
    kept.add("x\nfourth")
    assert kept.text() == "third" + "x\nfourth"
    assert kept.size == len(kept.text()) <= 20

    kept.add("")
    kept.add("0123456789" * 5)
    assert kept.text() == ("0123456789" * 5)[-20:]


def test_the_scrollback_keeps_short_output_whole():
    kept = TerminalScrollback(limit=100)
    kept.add("$ ls\r\n")
    kept.add("a.py  b.py\r\n")

    assert kept.text() == "$ ls\r\na.py  b.py\r\n"
    assert kept.size == len(kept.text())
    with pytest.raises(ValueError, match="at least 1"):
        TerminalScrollback(limit=0)


async def test_the_replay_is_bounded(rig, spawn):
    terminal_id = await rig.open()
    spawn.made[0].prints(b"x" * (TerminalScrollback.LIMIT + 5000))
    await wait_until(lambda: rig.terminals.get("chat-1", terminal_id).printed() != "")

    attached = await rig.attach(terminal_id, client="window-2")

    assert len(attached["scrollback"]) == TerminalScrollback.LIMIT


# ── closing and deleting end it ────────────────────────────────────


@real_shell
async def test_closing_a_terminal_ends_it_and_takes_it_off_the_list(shells):
    keep = await shells.open(session="chat-a")
    close = await shells.open(session="chat-a")
    pid = await _shell_pid(shells, close, "chat-a")

    closed = await shells.call(RpcMethod.TERMINAL_CLOSE, {"terminal_id": close}, session="chat-a")

    assert closed.error is None
    await wait_until(lambda: not alive(pid), 10)
    assert await shells.listed(session="chat-a") == [keep]
    gone = await shells.call(RpcMethod.TERMINAL_ATTACH, {"terminal_id": close}, session="chat-a")
    assert gone.code is RpcErrorCode.NOT_FOUND


@real_shell
async def test_deleting_a_chat_ends_its_terminals_and_no_other(shells):
    doomed = [await shells.open(session="chat-a") for _ in range(2)]
    other = await shells.open(session="chat-b")
    pids = [await _shell_pid(shells, t, "chat-a") for t in doomed]
    other_pid = await _shell_pid(shells, other, "chat-b")

    shells.terminals.session_deleted("chat-a")

    await wait_until(lambda: shells.terminals.count("chat-a") == 0)
    await wait_until(lambda: not any(alive(p) for p in pids), 10)
    assert await shells.listed(session="chat-a") == []
    assert await shells.listed(session="chat-b") == [other]
    assert alive(other_pid)
    for terminal_id in doomed:
        assert len(shells.wire.pushes("terminal_exited", terminal_id)) == 1


# ── where it starts ────────────────────────────────────────────────


@pytest.fixture
def directories(tmp_path: Path) -> PoolDirectories:
    launch = tmp_path / "launch"
    launch.mkdir()
    store = SessionDirectoryStore(tmp_path / "sessions.db")
    return PoolDirectories(store, ProjectDirs(project_dir=launch))


def _attached_to(directories: PoolDirectories, folder: Path) -> str:
    folder.mkdir()
    claimed = directories.claim("", str(folder))
    assert not isinstance(claimed, AttachRefused)
    return claimed


async def test_each_terminal_starts_in_its_chat_s_folder(tmp_path, spawn, directories):
    chat_a = _attached_to(directories, tmp_path / "repo-a")
    chat_b = _attached_to(directories, tmp_path / "repo-b")
    rig = Rig(tmp_path / "launch", spawn=spawn, folder=directories.dir_for)
    try:
        opened_a = await rig.call(RpcMethod.TERMINAL_OPEN, {"cols": 80, "rows": 24}, session=chat_a)
        opened_b = await rig.call(RpcMethod.TERMINAL_OPEN, {"cols": 80, "rows": 24}, session=chat_b)
        unbound = await rig.call(RpcMethod.TERMINAL_OPEN, {"cols": 80, "rows": 24}, session="")
    finally:
        await rig.terminals.close_all()

    assert [pty.cwd for pty in spawn.made] == [
        (tmp_path / "repo-a").resolve(),
        (tmp_path / "repo-b").resolve(),
        tmp_path / "launch",
    ]
    assert opened_a.result["cwd"] == str((tmp_path / "repo-a").resolve())
    assert opened_b.result["cwd"] == str((tmp_path / "repo-b").resolve())
    assert unbound.result["cwd"] == str(tmp_path / "launch")
