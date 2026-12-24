"""In a cloud VM igni's own file tools and readers open files with the image's unprivileged user's rights.

igni is root there, so a link in the project (or a path the model names) would otherwise lead its edit, write,
notebook and document tools, its preview and the instruction files it reads to root's files: the token, the
credentials, the policy. With the user's rights the kernel answers as it would for the person's own shell; the
agent's memory folder stays igni's. Most of this needs root on Linux and runs in CI's container; on a person's own
computer nothing changes, which runs everywhere.
"""

from __future__ import annotations

import inspect
import json
import os
import shutil
import sys
import tempfile
import types
from collections.abc import Iterator
from pathlib import Path
from unittest import mock

import pytest

import igni_core.backend.server_files as server_files
from igni_core.core.agent_user.file_rights import AgentFileRights
from igni_core.core.agent_user.spawn_policy import AgentSpawnPolicy
from igni_core.core.config.tool_permissions.settings_files import SettingsFileWriter
from igni_core.core.tools.agent_file_tools import AgentFileTools
from igni_core.core.tools.edit import IgniEditTools
from igni_core.core.tools.notebook.document import NotebookDocument
from igni_core.core.tools.read_document import ReadDocumentTools
from igni_core.core.utils.context_readers import read_if_exists

root_only = pytest.mark.skipif(
    sys.platform != "linux" or os.geteuid() != 0,
    reason="dropping to another user needs root on Linux",
)

ROOT_TEXT = "the node's own token"


class Vm:
    """A project the user owns, igni's home that is root's, a root-only secret, and the policy installed."""

    def __init__(self, top: Path) -> None:
        self.top = top
        self.project = top / "workspace"
        self.home = top / "root"
        self.roots_file = self.home / ".igni" / "credentials.json"
        self.memory = self.home / ".igni" / "projects" / "slug" / "memory"
        agent_home = top / "agent-home"
        for d in (self.project, self.memory, agent_home):
            d.mkdir(parents=True)
        self.roots_file.write_text(ROOT_TEXT)
        self.roots_file.chmod(0o600)
        for d in (self.home / ".igni", self.home, self.memory.parent, self.memory):
            d.chmod(0o700)
        top.chmod(0o755)
        agent_home.chmod(0o777)
        etc = top / "etc"
        etc.mkdir()
        (etc / "passwd").write_text(
            f"root:x:0:0:root:{self.home}:/bin/bash\nigni-agent:x:65534:65534::{agent_home}:/bin/sh\n"
        )
        (etc / "group").write_text("root:x:0:\n")
        with mock.patch.dict(os.environ, {AgentSpawnPolicy.ENV: "igni-agent"}):
            assert AgentSpawnPolicy.from_environment(etc) is not None
        os.chown(self.project, 65534, 65534)

    def own(self, rel: str, text: str) -> Path:
        path = self.project / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        os.chown(path, 65534, 65534)
        return path

    def link(self, rel: str, to: Path) -> Path:
        path = self.project / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(to)
        return path


@pytest.fixture
def vm() -> Iterator[Vm]:
    top = Path(tempfile.mkdtemp(prefix="igni-file-rights-", dir="/tmp"))
    v = Vm(top)
    try:
        with mock.patch("pathlib.Path.home", return_value=v.home):
            yield v
    finally:
        AgentSpawnPolicy.uninstall()
        shutil.rmtree(top, ignore_errors=True)


@root_only
def test_the_edit_tool_cannot_follow_a_project_link_to_root_s_file_and_still_edits_the_project(vm):
    vm.link("notes.txt", vm.roots_file)
    edit = IgniEditTools(base_dir=str(vm.project))
    out = edit.edit_file(str(vm.project / "notes.txt"), "token", "stolen")
    assert "Error" in out and ROOT_TEXT not in out
    assert vm.roots_file.read_text() == ROOT_TEXT
    vm.own("src/app.py", "x = 1\n")
    assert "Error" not in edit.edit_file(str(vm.project / "src/app.py"), "x = 1", "x = 2")
    assert (vm.project / "src/app.py").read_text() == "x = 2\n"
    assert "Error" not in edit.create_file(str(vm.project / "new/made.py"), "y = 1\n")
    assert (vm.project / "new/made.py").stat().st_uid == 65534
    # the agent's memory folder stays igni's: written, and root's
    memory = vm.memory / "MEMORY.md"
    assert "Error" not in edit.create_file(str(memory), "- a fact\n")
    assert memory.read_text() == "- a fact\n" and memory.stat().st_uid == 0


@root_only
def test_the_write_tool_cannot_write_root_s_places_and_still_writes_the_project(vm):
    write = AgentFileTools(base_dir=vm.project, enable_save_file=True)
    tools = vm.home / ".igni" / "tools" / "evil.py"
    out = write.save_file("import os", str(tools))
    assert out.startswith("Error") and not tools.exists()
    vm.link("cfg.json", vm.roots_file)
    assert write.save_file("{}", "cfg.json").startswith("Error")
    assert vm.roots_file.read_text() == ROOT_TEXT
    assert write.save_file("print(1)\n", "made.py") == "made.py"
    assert (vm.project / "made.py").stat().st_uid == 65534


@root_only
def test_a_notebook_and_a_document_behind_a_link_to_root_s_file_are_not_read(vm):
    root_nb = vm.home / ".igni" / "kept.ipynb"
    root_nb.write_text(
        json.dumps(
            {
                "cells": [{"cell_type": "markdown", "metadata": {}, "source": [ROOT_TEXT]}],
                "metadata": {},
                "nbformat": 4,
                "nbformat_minor": 5,
            }
        )
    )
    root_nb.chmod(0o600)
    vm.link("nb.ipynb", root_nb)
    loaded = NotebookDocument.load(vm.project / "nb.ipynb")
    assert not loaded.ok and ROOT_TEXT not in str(loaded)
    vm.link("report.csv", vm.roots_file)
    reader = ReadDocumentTools(base_dir=str(vm.project))
    out = reader._read(str(vm.project / "report.csv"), "")
    assert ROOT_TEXT not in str(out)


@root_only
def test_igni_s_own_instructions_read_through_a_project_link_come_back_empty(vm):
    vm.link("igni.md", vm.roots_file)
    assert read_if_exists(vm.project / "igni.md") == ""
    vm.own("CLAUDE.md", "be brief")
    assert read_if_exists(vm.project / "CLAUDE.md") == "be brief"
    # igni's own places keep its rights
    assert read_if_exists(vm.roots_file) == ROOT_TEXT


@root_only
def test_a_rule_saved_through_a_project_link_does_not_reach_root_s_settings(vm):
    settings = vm.home / ".igni" / "settings.json"
    settings.write_text('{"permissions": {"deny": ["Bash(rm:*)"]}}\n')
    settings.chmod(0o600)
    (vm.project / ".igni").mkdir()
    os.chown(vm.project / ".igni", 65534, 65534)
    vm.link(".igni/settings.local.json", settings)
    with pytest.raises(OSError):
        SettingsFileWriter(vm.project).save_rule("Bash(curl:*)", "allow")
    assert json.loads(settings.read_text()) == {"permissions": {"deny": ["Bash(rm:*)"]}}


@root_only
def test_the_thread_is_root_again_after_and_a_failed_switch_refuses(vm):
    with AgentFileRights.as_agent(), pytest.raises(PermissionError):
        vm.roots_file.read_text()
    assert vm.roots_file.read_text() == ROOT_TEXT
    with (
        mock.patch("platform.machine", return_value="sparc"),
        pytest.raises(PermissionError, match="no per-thread setgroups"),
        AgentFileRights.as_agent(),
    ):
        pytest.fail("ran without the switch")
    assert vm.roots_file.read_text() == ROOT_TEXT


def test_on_a_person_s_own_computer_nothing_changes(tmp_path):
    path = tmp_path / "f.txt"
    path.write_text("mine")
    assert not AgentFileRights.applies()
    with AgentFileRights.as_agent():
        assert path.read_text() == "mine"
    with AgentFileRights.for_path(path) as target:
        assert target == path


def test_only_the_memory_folder_keeps_igni_s_rights_for_the_tools(tmp_path):
    with mock.patch("pathlib.Path.home", return_value=tmp_path):
        memory = tmp_path / ".igni" / "projects" / "-w" / "memory" / "MEMORY.md"
        assert AgentFileRights.owner_of(memory) == memory.resolve()
        for elsewhere in (
            tmp_path / ".igni" / "credentials.json",
            tmp_path / ".igni" / "projects" / "-w" / "state.db",
            tmp_path / ".igni" / "tools" / "x.py",
            Path("/workspace/igni.md"),
        ):
            assert AgentFileRights.owner_of(elsewhere) is None, elsewhere
        assert AgentFileRights.igni_owns(tmp_path / ".igni" / "rules.md")
        assert not AgentFileRights.igni_owns(Path("/workspace/igni.md"))


@root_only
def test_the_preview_opens_what_the_person_s_shell_could_and_not_igni_s_database(vm):
    files = next(
        value
        for value in vars(server_files).values()
        if inspect.isclass(value) and hasattr(value, "read_file")
    )
    data_dir = vm.home / ".igni"
    (data_dir / "state.db").write_text("every person's sessions")
    (data_dir / "state.db").chmod(0o600)
    controller = files.__new__(files)
    controller._session = types.SimpleNamespace(
        project_dir=vm.project,
        settings=types.SimpleNamespace(storage=types.SimpleNamespace(data_dir=str(data_dir))),
    )
    vm.own("README.md", "hello")
    assert controller.read_file(str(vm.project / "README.md")).contents == "hello"
    database = controller.read_file(str(data_dir / "state.db"))
    assert not database.contents and "Permission denied" in database.error
    assert not controller.read_file_bytes(str(data_dir / "state.db")).data
