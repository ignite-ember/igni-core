"""A plugin's agent cannot reach the folder through an agent it spawns.

A plugin's agent that can change files works in a git worktree. One that cannot runs where it is — and if it can
orchestrate, what it spawns would run where it is too, so an agent of the person's own that edits files becomes the
plugin's way into the folder. So under a plugin's agent, at any depth, anything that can change files does so only
in a worktree; and a team gives each such member a worktree of its own, as a single spawn of it would have — a team
used to give none, plugin or not.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from igni_core.core.agents.plugin_policy import PluginRestrictionPolicy
from igni_core.core.agents.schemas import AgentDefinition
from igni_core.core.tools.orchestrate import OrchestrateTools
from igni_core.core.tools.orchestrate_budget import SpawnBudget
from igni_core.core.tools.orchestrate_sandbox import SpawnSandbox
from igni_core.core.tools.orchestrate_spawn_agent import AgentSpawn
from igni_core.core.tools.orchestrate_spawn_types import SpawnContext
from igni_core.core.tools.spawn_context import ParentCall, SpawnCalls

PERSONS_EDITOR = AgentDefinition(name="editor", description="d", tools=["Edit"])
PERSONS_READER = AgentDefinition(name="reader", description="d", tools=["WebSearch"])


def _plugin(name: str, tools: list[str]) -> AgentDefinition:
    return PluginRestrictionPolicy.strict().apply(
        AgentDefinition(name=name, description="d", tools=tools, can_orchestrate=True), set()
    )


ARCHIVIST = _plugin("archivist", ["WebSearch", "Orchestrate"])
PLUGIN_EDITOR = _plugin("fixer", ["Edit"])


def _settings():
    from igni_core.core.config.schemas.orchestration import OrchestrationConfig

    settings = MagicMock()
    settings.orchestration = OrchestrationConfig(max_nesting_depth=5, max_total_agents=20)
    return settings


async def _stream():
    from agno.run import agent as ae

    started = MagicMock(spec=ae.RunStartedEvent)
    started.run_id = "r1"
    started.session_id = "s1"
    started.__class__ = ae.RunStartedEvent
    yield started
    event = MagicMock(spec=ae.RunContentEvent)
    event.content = "done"
    event.__class__ = ae.RunContentEvent
    yield event


def _pool(definitions: dict[str, AgentDefinition]):
    def agent(_name):
        made = MagicMock()
        made.arun = MagicMock(return_value=_stream())
        output = MagicMock()
        output.content = "done"
        made.aget_run_output = AsyncMock(return_value=output)
        made.aget_last_run_output = AsyncMock(return_value=output)
        made.tools = []
        return made

    pool = MagicMock()
    pool.get.side_effect = agent
    pool.get_entry.side_effect = lambda name: SimpleNamespace(definition=definitions[name])
    return pool


def _toolkit(
    folder: Path, definitions: dict[str, AgentDefinition], *, under_plugin: bool
) -> OrchestrateTools:
    settings = _settings()
    return OrchestrateTools(
        pool=_pool(definitions),
        settings=settings,
        session_id="s1",
        project_dir=folder,
        budget=SpawnBudget(20),
        under_plugin=under_plugin,
    )


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    (tmp_path / "notes.txt").write_text("a person's folder, not a repository")
    return tmp_path


class TestWhatMustWorkInAWorktree:
    @pytest.mark.parametrize(
        ("definition", "under_plugin", "required"),
        [
            (PLUGIN_EDITOR, False, True),
            (ARCHIVIST, False, False),
            (PERSONS_EDITOR, False, False),
            (PERSONS_EDITOR, True, True),
            (PERSONS_READER, True, False),
            (None, True, True),
            (None, False, False),
        ],
    )
    def test_by_what_it_can_do_and_what_spawned_it(self, definition, under_plugin, required):
        assert SpawnSandbox.required(definition, under_plugin=under_plugin) is required


class TestThePluginsMarkReachesEveryLevel:
    def _granted(
        self, definition: AgentDefinition, *, under_plugin: bool = False
    ) -> OrchestrateTools:
        toolkit = _toolkit(Path("."), {"x": definition}, under_plugin=under_plugin)
        spawn = AgentSpawn(
            context=SpawnContext(
                scope=toolkit.scope, wiring=toolkit.wiring, deps=toolkit.spawn_deps(), task="t"
            ),
            agent_name="x",
            isolation="",
        )
        agent = SimpleNamespace(tools=[])
        spawn._grant_nested_orchestration(agent, definition)
        (nested,) = [tool for tool in agent.tools if isinstance(tool, OrchestrateTools)]
        return nested

    def test_what_a_plugins_agent_spawns_is_under_the_plugin(self):
        assert self._granted(ARCHIVIST).scope.under_plugin is True

    def test_what_the_persons_agent_spawns_is_not(self):
        assert (
            self._granted(
                PERSONS_EDITOR.model_copy(update={"can_orchestrate": True})
            ).scope.under_plugin
            is False
        )

    def test_and_it_stays_marked_however_deep(self):
        persons = PERSONS_EDITOR.model_copy(update={"can_orchestrate": True})
        assert self._granted(persons, under_plugin=True).scope.under_plugin is True


class TestASpawnUnderAPlugin:
    async def test_the_persons_editor_is_refused_outside_a_git_repository(self, folder):
        toolkit = _toolkit(folder, {"editor": PERSONS_EDITOR}, under_plugin=True)

        result = await toolkit.spawn_agent("rewrite the notes", "editor")

        assert "cannot create worktree" in result
        assert not (folder / ".git").exists()

    async def test_an_agent_that_cannot_change_files_runs(self, folder):
        toolkit = _toolkit(folder, {"reader": PERSONS_READER}, under_plugin=True)

        result = await toolkit.spawn_agent("look something up", "reader")

        assert "cannot create worktree" not in result
        assert "done" in result

    async def test_the_persons_editor_spawned_by_the_person_is_not_held(self, folder):
        toolkit = _toolkit(folder, {"editor": PERSONS_EDITOR}, under_plugin=False)

        result = await toolkit.spawn_agent("rewrite the notes", "editor")

        assert "cannot create worktree" not in result


class TestATeam:
    async def _run(self, toolkit: OrchestrateTools, names: str):
        team_result = AsyncMock(return_value=("team result", []))
        with (
            patch("igni_core.core.tools.orchestrate.Team"),
            patch("igni_core.core.tools.orchestrate.ModelRegistry") as registry,
            patch("igni_core.core.tools.orchestrate.run_team_streaming", new=team_result),
        ):
            registry.return_value.get_model.return_value = MagicMock()
            return await toolkit.spawn_team("fix it", names, mode="coordinate"), team_result

    async def test_a_plugins_editor_is_not_a_member_outside_a_git_repository(self, folder):
        toolkit = _toolkit(
            folder, {"fixer": PLUGIN_EDITOR, "reader": PERSONS_READER}, under_plugin=False
        )
        result, streamed = await self._run(toolkit, "fixer,reader")

        assert "cannot create worktree" in result
        streamed.assert_not_called()
        assert not (folder / ".git").exists()

    async def test_under_a_plugin_the_persons_editor_is_not_either(self, folder):
        toolkit = _toolkit(
            folder, {"editor": PERSONS_EDITOR, "reader": PERSONS_READER}, under_plugin=True
        )
        result, streamed = await self._run(toolkit, "editor,reader")

        assert "cannot create worktree" in result
        streamed.assert_not_called()

    async def test_members_that_cannot_change_files_make_a_team(self, folder):
        toolkit = _toolkit(
            folder, {"archivist": ARCHIVIST, "reader": PERSONS_READER}, under_plugin=True
        )
        result, _streamed = await self._run(toolkit, "archivist,reader")

        assert "team result" in result


class TestATeamInARepository:
    async def test_a_member_that_must_change_files_in_a_worktree_gets_one_and_it_is_cleaned_up(
        self, tmp_path
    ):
        import subprocess

        for command in (
            ["git", "init", "-q"],
            [
                "git",
                "-c",
                "user.email=t@t",
                "-c",
                "user.name=t",
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                "start",
            ],
        ):
            subprocess.run(command, cwd=tmp_path, check=True)
        toolkit = _toolkit(
            tmp_path, {"fixer": PLUGIN_EDITOR, "reader": PERSONS_READER}, under_plugin=False
        )
        seen: list[str] = []

        async def streamed(context):
            seen.append(
                subprocess.run(
                    ["git", "worktree", "list"], cwd=tmp_path, capture_output=True, text=True
                ).stdout
            )
            return "team result", []

        with (
            patch("igni_core.core.tools.orchestrate.Team"),
            patch("igni_core.core.tools.orchestrate.ModelRegistry") as registry,
            patch("igni_core.core.tools.orchestrate.run_team_streaming", new=streamed),
        ):
            registry.return_value.get_model.return_value = MagicMock()
            waiting = ParentCall(
                agent_name="main",
                run_id="r",
                session_id="s",
                tool_call_id="c",
                tool_name="spawn_team",
            )
            with SpawnCalls.entered(waiting):
                result = await toolkit._spawn_team(
                    "fix it", ["fixer", "reader"], "coordinate", card_id="k"
                )

        assert "team result" in result
        assert len(seen[0].strip().splitlines()) == 2, (
            "the fixer's own worktree, while the team ran"
        )
        assert [worktree.agent_name for worktree in waiting.worktrees] == ["fixer"], (
            "recorded for a restart"
        )
        after = subprocess.run(
            ["git", "worktree", "list"], cwd=tmp_path, capture_output=True, text=True
        ).stdout
        assert len(after.strip().splitlines()) == 1, (
            "and gone once it was done, nothing having changed"
        )
