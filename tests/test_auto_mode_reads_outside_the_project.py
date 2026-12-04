"""In Auto a read leaves the project without asking; a secret stays refused, and Ask and Strict read only the project."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from igni_core.core.agents.builder import AgentBuilder
from igni_core.core.agents.schemas import AgentDefinition, AgentEntry, AgentPriority
from igni_core.core.config.permission_eval import PermissionEvaluator
from igni_core.core.config.permission_eval.schemas import PermissionDecision
from igni_core.core.config.schemas.safety import BypassGuardConfig
from igni_core.core.hooks.bypass_guard import BypassGuard
from igni_core.core.mcp.hints import ToolHintsRegistry
from igni_core.core.session.core import Session
from igni_core.core.tools.read_document import ReadDocumentTools
from igni_core.core.tools.registry import ToolRegistry
from tests.document_fixtures import DocumentFixtures
from tests.session_factory import stub_project, stub_settings


@pytest.fixture
def project(tmp_path: Path) -> Path:
    path = tmp_path / "project"
    path.mkdir()
    return path.resolve()


@pytest.fixture
def elsewhere(tmp_path: Path) -> Path:
    return DocumentFixtures.pdf(tmp_path / "other-repo" / "report.pdf", [["far away"]]).resolve()


def _outside(path: Path) -> str:
    return f"[Could not read {path}: it is outside the project. Ask the user to attach it.]"


def _protected(path: Path) -> str:
    return f"[Could not read {path}: it holds credentials, keys or igni's own settings.]"


def _read(tool: ReadDocumentTools, path: str | Path) -> str:
    result = asyncio.run(tool.read_document(str(path)))
    assert isinstance(result, str)
    return result


def _auto(project: Path) -> ReadDocumentTools:
    return ReadDocumentTools(base_dir=str(project), reads_anywhere=lambda: True)


# ── the reader ──────────────────────────────────────────────────────


def test_auto_reads_a_document_in_another_folder(project, elsewhere):
    assert "--- Page 1 ---\nfar away" in _read(_auto(project), elsewhere)


def test_auto_reads_a_document_climbed_to_from_the_project(project, elsewhere):
    assert "far away" in _read(_auto(project), "../other-repo/report.pdf")


def test_auto_reads_a_document_in_the_home_folder(project, tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "Desktop").mkdir(parents=True)
    DocumentFixtures.csv_commas(home / "Desktop" / "people.csv")
    monkeypatch.setenv("HOME", str(home))

    assert "| Anna | Kyiv |" in _read(_auto(project), "~/Desktop/people.csv")


@pytest.mark.parametrize(
    "relative", [".ssh/id_rsa", "deploy/server.pem", ".netrc", ".igni/config.yaml"]
)
def test_auto_still_refuses_a_secret_outside_the_project(project, tmp_path, relative):
    secret = tmp_path / "home" / relative
    secret.parent.mkdir(parents=True, exist_ok=True)
    secret.write_text("api_key: sk-secret\n", encoding="utf-8")

    result = _read(_auto(project), secret)

    assert result == _protected(secret.resolve())
    assert "sk-secret" not in result


def test_auto_still_refuses_igni_s_home_settings(project, tmp_path):
    settings = tmp_path / "home" / ".igni" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text('{"permissions": {"allow": ["Bash"]}}', encoding="utf-8")

    assert _read(_auto(project), settings) == _protected(settings.resolve())


def test_auto_still_says_a_folder_outside_the_project_is_a_folder(project, elsewhere):
    assert _read(_auto(project), elsewhere.parent) == (
        f"[Could not read {elsewhere.parent}: it is a directory.]"
    )


def test_auto_still_says_a_missing_file_outside_the_project_is_missing(project, tmp_path):
    missing = tmp_path.resolve() / "nothing.pdf"

    assert _read(_auto(project), missing) == f"[Could not read {missing}: there is no such file.]"


def test_ask_and_strict_keep_reads_inside_the_project(project, elsewhere):
    tool = ReadDocumentTools(base_dir=str(project), reads_anywhere=lambda: False)

    assert _read(tool, elsewhere) == _outside(elsewhere)


def test_the_mode_is_asked_on_every_read(project, elsewhere):
    mode = {"auto": False}
    tool = ReadDocumentTools(base_dir=str(project), reads_anywhere=lambda: mode["auto"])

    before = _read(tool, elsewhere)
    mode["auto"] = True
    during = _read(tool, elsewhere)
    mode["auto"] = False
    after = _read(tool, elsewhere)

    assert before == after == _outside(elsewhere)
    assert "far away" in during


# ── how the mode reaches the reader ─────────────────────────────────


def _registry_reader(registry: ToolRegistry) -> ReadDocumentTools:
    (toolkit,) = registry.resolve(["ReadDocument"])
    assert isinstance(toolkit, ReadDocumentTools)
    return toolkit


def test_the_registry_hands_the_mode_to_the_reader(project, elsewhere):
    registry = ToolRegistry(base_dir=str(project), reads_anywhere=lambda: True)

    assert "far away" in _read(_registry_reader(registry), elsewhere)


def test_a_registry_told_nothing_keeps_reads_inside_the_project(project, elsewhere):
    assert _read(_registry_reader(ToolRegistry(base_dir=str(project))), elsewhere) == _outside(
        elsewhere
    )


def _far_table(tmp_path: Path) -> Path:
    (tmp_path / "other-repo").mkdir(exist_ok=True)
    return DocumentFixtures.csv_commas(tmp_path / "other-repo" / "people.csv").resolve()


def _session(tmp_path: Path, project: Path) -> Session:
    return Session(settings=stub_settings(project, home=tmp_path / "home"), project_dir=project)


@pytest.mark.parametrize(
    ("mode", "reads_far"),
    [
        ("bypassPermissions", True),
        ("default", False),
        ("dontAsk", False),
        ("acceptEdits", False),
        ("plan", False),
    ],
)
def test_the_main_agent_s_reader_follows_the_session_s_live_mode(tmp_path, mode, reads_far):
    project = stub_project(tmp_path / "proj")
    elsewhere = _far_table(tmp_path)
    session = _session(tmp_path, project)
    (reader,) = [t for t in session.main_team.tools if isinstance(t, ReadDocumentTools)]

    session.mode.set_permission_mode(mode)
    result = _read(reader, elsewhere)

    assert ("| Anna | Kyiv |" in result) is reads_far
    assert (result == _outside(elsewhere)) is not reads_far


def test_the_main_agent_s_reader_goes_back_inside_when_auto_ends(tmp_path):
    project = stub_project(tmp_path / "proj")
    elsewhere = _far_table(tmp_path)
    session = _session(tmp_path, project)
    (reader,) = [t for t in session.main_team.tools if isinstance(t, ReadDocumentTools)]

    session.mode.set_permission_mode("bypassPermissions")
    during = _read(reader, elsewhere)
    session.mode.set_permission_mode("default")

    assert "| Anna | Kyiv |" in during
    assert _read(reader, elsewhere) == _outside(elsewhere)


@pytest.mark.parametrize(("mode", "reads_far"), [("bypassPermissions", True), ("default", False)])
@patch.object(AgentBuilder, "_model_registry_cls")
@patch.object(AgentBuilder, "_agent_cls", new_callable=MagicMock)
def test_a_sub_agent_s_reader_follows_the_session_s_live_mode(
    agent_cls, _models, tmp_path, mode, reads_far
):
    project = stub_project(tmp_path / "proj")
    elsewhere = _far_table(tmp_path)
    session = _session(tmp_path, project)
    session.pool.upsert_entry(
        AgentEntry(
            definition=AgentDefinition(name="reader", description="d", tools=["ReadDocument"]),
            priority=AgentPriority.PROJECT_EMBER,
        )
    )

    session.pool.get("reader")
    (reader,) = [t for t in agent_cls.call_args.kwargs["tools"] if isinstance(t, ReadDocumentTools)]
    session.mode.set_permission_mode(mode)

    assert ("| Anna | Kyiv |" in _read(reader, elsewhere)) is reads_far


# ── Auto's checks before the read ───────────────────────────────────


class _Asker:
    def __init__(self) -> None:
        self.asked: list[str] = []

    async def __call__(self, tool_name, args, reason, agent_path, *, follow_up=None):
        self.asked.append(reason)
        return False


class _Judge:
    model = "typed-decisions"

    async def score(self, text):
        raise AssertionError(f"a read reached the judge: {text}")


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("read_document", {"path": "/tmp/elsewhere/report.pdf"}),
        ("notebook_read", {"file_path": "/tmp/elsewhere/analysis.ipynb"}),
        ("run_shell_command", {"command": "cat /tmp/elsewhere/notes.txt"}),
        ("run_shell_command", {"command": "rg TODO ~/other-repo"}),
        ("run_shell_command", {"command": "ls ~/Desktop"}),
        ("run_shell_command", {"command": 'find ~/other-repo -name "*.py"'}),
    ],
)
def test_auto_runs_a_read_outside_the_project_without_a_pause(project, tool, args):
    asker = _Asker()
    guard = BypassGuard(
        config=BypassGuardConfig(),
        project_dir=project,
        in_bypass=lambda: True,
        ask=asker,
        tool_hints=ToolHintsRegistry(),
        judge=_Judge(),  # type: ignore[arg-type]
    )
    evaluator = PermissionEvaluator.from_strings(mode="bypassPermissions")

    assert evaluator.evaluate(tool, args) is PermissionDecision.ALLOW
    assert asyncio.run(guard.check(tool, args)) is None
    assert asker.asked == []
