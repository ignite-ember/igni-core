"""A spawn continued after a restart works where it worked: in its worktree, or not at all.

A sub-agent paused for an approval outlives the backend; when the person answers after a restart, the agent is
continued from the pool — and a fresh pool agent's tools point at the folder. An agent that worked in a git worktree
would have gone on writing in the folder instead. So a spawn records its worktree on the call waiting for it, and a
continuation points every agent it runs back at the worktree it had; when that worktree is gone, or the agent must
change files in one and none was recorded, it says so and runs nothing.
"""

from __future__ import annotations

import subprocess
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from igni_core.backend.cold_spawn_resume import ColdSpawnResume
from igni_core.core.agents.plugin_policy import PluginRestrictionPolicy
from igni_core.core.agents.schemas import AgentDefinition
from igni_core.core.approvals.records import SpawnLink
from igni_core.core.hitl.models import RestoredRun
from igni_core.core.sub_agent_hitl import SubAgentHITLCoordinator
from igni_core.core.tools.orchestrate import OrchestrateTools
from igni_core.core.tools.orchestrate_budget import SpawnBudget
from igni_core.core.tools.spawn_context import ParentCall, SpawnCalls, SpawnWorktree
from igni_core.protocol import messages as msg

MAIN = "main"
PERSONS_EDITOR = AgentDefinition(name="editor", description="d", tools=["Edit"])
PLUGIN_EDITOR = PluginRestrictionPolicy.strict().apply(
    AgentDefinition(name="fixer", description="d", tools=["Edit"]), set()
)
ARCHIVIST = PluginRestrictionPolicy.strict().apply(
    AgentDefinition(
        name="archivist", description="d", tools=["WebSearch", "Orchestrate"], can_orchestrate=True
    ),
    set(),
)


class FileTool:
    """A toolkit that works in a folder, as igni's file and shell tools do."""

    def __init__(self, base_dir: Path) -> None:
        self.base_dir = base_dir


class Pool:
    db = None

    def __init__(self, definitions: dict[str, AgentDefinition], folder: Path) -> None:
        self.definitions = definitions
        self.folder = folder
        self.handed: list[Any] = []

    def get(self, name: str) -> Any:
        if name not in self.definitions:
            return None
        agent = SimpleNamespace(name=name, tools=[FileTool(self.folder)])
        self.handed.append(agent)
        return agent

    def get_entry(self, name: str) -> Any:
        definition = self.definitions.get(name)
        return SimpleNamespace(definition=definition) if definition is not None else None

    def missing(self, name: str) -> str:
        return f"No agent named {name!r}."


class MainTeam:
    name = MAIN

    def __init__(self) -> None:
        self.tools: list[Any] = []
        self.continued: list[Any] = []

    async def acontinue_run(self, **kwargs: Any) -> AsyncIterator[msg.Message]:
        self.continued.append(kwargs["run_response"])
        return
        yield  # pragma: no cover


def _call(
    agent: str, tool: str, worktrees: list[SpawnWorktree] | None = None, **args: Any
) -> ParentCall:
    return ParentCall(
        agent_name=agent,
        run_id=f"run-{agent}",
        session_id="sess",
        tool_call_id=f"call-{agent}",
        tool_name=tool,
        tool_args=args,
        messages=[
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": f"call-{agent}", "function": {"name": tool, "arguments": "{}"}}
                ],
            }
        ],
        worktrees=worktrees or [],
    )


def _session(pool: Pool) -> SimpleNamespace:
    return SimpleNamespace(
        main_team=MainTeam(), pool=pool, sub_agent_hitl=SubAgentHITLCoordinator()
    )


async def _through(stream: AsyncIterator[msg.Message]) -> AsyncIterator[msg.Message]:
    async for proto in stream:
        yield proto


async def _resume(
    session: SimpleNamespace, link: SpawnLink, monkeypatch
) -> tuple[list[msg.Message], list[Any]]:
    resume = ColdSpawnResume(session, _through)
    continued: list[Any] = []

    async def continue_agent(agent, name, **_: Any) -> str:
        continued.append(agent)
        return "done"

    monkeypatch.setattr(resume, "_continue_agent", continue_agent)
    out = [
        proto
        async for proto in resume.resume(
            RestoredRun(run_id="run-child", requirements=[], link=link)
        )
    ]
    return out, continued


def _link(name: str, *parents: ParentCall) -> SpawnLink:
    return SpawnLink(
        run_id="run-child",
        session_id="sess",
        agent_session_id="child-sess",
        agent_name=name,
        parents=list(parents),
    )


def _refused(out: list[msg.Message]) -> str:
    errors = [m.text for m in out if isinstance(m, msg.Error)]
    return errors[0] if errors else ""


class TestTheWorktreeIsRecorded:
    def test_on_the_call_running_the_spawn(self, tmp_path):
        call = _call(MAIN, "spawn_agent", agent_name="fixer")
        with SpawnCalls.entered(call):
            SpawnCalls.note_worktree("fixer", tmp_path / "wt")
        assert call.worktrees == [SpawnWorktree(agent_name="fixer", path=str(tmp_path / "wt"))]

    def test_and_kept_through_the_journal(self, tmp_path):
        call = _call(
            MAIN,
            "spawn_agent",
            [SpawnWorktree(agent_name="fixer", path=str(tmp_path))],
            agent_name="fixer",
        )
        assert ParentCall.model_validate(call.model_dump(mode="json")).worktrees == call.worktrees

    def test_a_call_recorded_before_worktrees_were_reads_back_with_none(self):
        stored = _call(MAIN, "spawn_agent", agent_name="fixer").model_dump(mode="json")
        del stored["worktrees"]
        assert ParentCall.model_validate(stored).worktrees == []

    async def test_by_a_spawn_that_worked_in_one(self, tmp_path):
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
        settings = MagicMock()
        from igni_core.core.config.schemas.orchestration import OrchestrationConfig

        settings.orchestration = OrchestrationConfig(max_nesting_depth=5, max_total_agents=20)
        pool = MagicMock()
        agent = MagicMock()
        agent.tools = []

        async def stream():
            from agno.run import agent as ae

            event = MagicMock(spec=ae.RunContentEvent)
            event.content = "done"
            event.__class__ = ae.RunContentEvent
            yield event

        agent.arun = MagicMock(return_value=stream())
        agent.aget_last_run_output = AsyncMock(return_value=SimpleNamespace(content="done"))
        agent.aget_run_output = AsyncMock(return_value=SimpleNamespace(content="done"))
        pool.get.return_value = agent
        pool.get_entry.return_value = SimpleNamespace(definition=PLUGIN_EDITOR)
        toolkit = OrchestrateTools(
            pool=pool,
            settings=settings,
            session_id="s1",
            project_dir=tmp_path,
            budget=SpawnBudget(5),
        )
        call = _call(MAIN, "spawn_agent", agent_name="fixer")

        with SpawnCalls.entered(call):
            await toolkit._spawn_one("fix it", "fixer")

        (recorded,) = call.worktrees
        assert recorded.agent_name == "fixer"
        assert Path(recorded.path) != tmp_path


class TestAContinuation:
    async def test_works_in_the_worktree_it_had(self, tmp_path, monkeypatch):
        worktree = tmp_path / "wt"
        worktree.mkdir()
        session = _session(Pool({"fixer": PLUGIN_EDITOR}, tmp_path))
        link = _link(
            "fixer",
            _call(
                MAIN,
                "spawn_agent",
                [SpawnWorktree(agent_name="fixer", path=str(worktree))],
                agent_name="fixer",
            ),
        )

        out, continued = await _resume(session, link, monkeypatch)

        assert _refused(out) == ""
        (agent,) = continued
        assert [tool.base_dir for tool in agent.tools] == [worktree]

    async def test_runs_nothing_when_that_worktree_is_gone(self, tmp_path, monkeypatch):
        session = _session(Pool({"fixer": PLUGIN_EDITOR}, tmp_path))
        gone = tmp_path / "removed"
        link = _link(
            "fixer",
            _call(
                MAIN,
                "spawn_agent",
                [SpawnWorktree(agent_name="fixer", path=str(gone))],
                agent_name="fixer",
            ),
        )

        out, continued = await _resume(session, link, monkeypatch)

        assert "cannot be continued safely" in _refused(out)
        assert "fixer" in _refused(out)
        assert continued == []
        assert session.main_team.continued == []

    async def test_runs_nothing_when_it_must_work_in_one_and_none_was_recorded(
        self, tmp_path, monkeypatch
    ):
        session = _session(Pool({"fixer": PLUGIN_EDITOR}, tmp_path))
        link = _link("fixer", _call(MAIN, "spawn_agent", agent_name="fixer"))

        out, continued = await _resume(session, link, monkeypatch)

        assert "was not recorded" in _refused(out)
        assert continued == []

    async def test_the_persons_editor_under_a_plugins_agent_is_held_to_it_too(
        self, tmp_path, monkeypatch
    ):
        session = _session(Pool({"editor": PERSONS_EDITOR, "archivist": ARCHIVIST}, tmp_path))
        link = _link(
            "editor",
            _call("archivist", "spawn_agent", agent_name="editor"),
            _call(MAIN, "spawn_agent", agent_name="archivist"),
        )

        out, continued = await _resume(session, link, monkeypatch)

        assert "editor changes files only in a worktree" in _refused(out)
        assert continued == []

    async def test_the_persons_own_agent_goes_on_where_it_was(self, tmp_path, monkeypatch):
        session = _session(Pool({"editor": PERSONS_EDITOR}, tmp_path))
        link = _link("editor", _call(MAIN, "spawn_agent", agent_name="editor"))

        out, continued = await _resume(session, link, monkeypatch)

        assert _refused(out) == ""
        (agent,) = continued
        assert [tool.base_dir for tool in agent.tools] == [tmp_path]
        assert len(session.main_team.continued) == 1

    async def test_an_agent_waiting_above_works_in_its_own_worktree_when_continued(
        self, tmp_path, monkeypatch
    ):
        reader = AgentDefinition(name="reader", description="d", tools=["WebSearch"])
        fixers = tmp_path / "fixer-wt"
        fixers.mkdir()
        session = _session(Pool({"reader": reader, "fixer": PLUGIN_EDITOR}, tmp_path))
        link = _link(
            "reader",
            _call("fixer", "spawn_agent", agent_name="reader"),
            _call(
                MAIN,
                "spawn_agent",
                [SpawnWorktree(agent_name="fixer", path=str(fixers))],
                agent_name="fixer",
            ),
        )

        out, continued = await _resume(session, link, monkeypatch)

        assert _refused(out) == ""
        resumed_reader, continued_fixer = continued
        assert [tool.base_dir for tool in resumed_reader.tools] == [tmp_path]
        assert [tool.base_dir for tool in continued_fixer.tools] == [fixers]


class TestATeamContinued:
    async def test_puts_each_member_back_in_the_worktree_it_had(self, tmp_path, monkeypatch):
        reader = AgentDefinition(name="reader", description="d", tools=["WebSearch"])
        fixers = tmp_path / "fixer-wt"
        fixers.mkdir()
        pool = Pool({"fixer": PLUGIN_EDITOR, "reader": reader}, tmp_path)
        session = _session(pool)
        session.main_team.tools = [MagicMock(spec=OrchestrateTools)]
        resume = ColdSpawnResume(session, _through)
        members = [pool.get("fixer"), pool.get("reader")]
        from igni_core.core.tools.orchestrate_spawn_types import SubTeamBuildResult

        monkeypatch.setattr(
            resume, "_rebuilt_team", lambda link: SubTeamBuildResult(team=object(), members=members)
        )
        monkeypatch.setattr(resume, "_orchestrate_tools", lambda: object())

        class Handler:
            async def run(self):
                return "team done", []

        monkeypatch.setattr(resume, "_team_handler", lambda *a, **k: Handler())
        link = _link(
            "fixer",
            _call(
                MAIN,
                "spawn_team",
                [SpawnWorktree(agent_name="fixer", path=str(fixers))],
                agent_names="fixer,reader",
            ),
        )

        out = [
            proto
            async for proto in resume.resume(
                RestoredRun(run_id="run-child", requirements=[], link=link)
            )
        ]

        assert _refused(out) == ""
        assert [tool.base_dir for tool in members[0].tools] == [fixers]
        assert [tool.base_dir for tool in members[1].tools] == [tmp_path]
