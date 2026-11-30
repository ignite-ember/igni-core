"""Only the person gives a scheduled task Auto; the agent reaches Ask or Strict at most.

Auto runs a task's calls without asking. Like ``/bypass`` (``core/tools/slash.py``)
that is the person's decision, so every path the agent has to a task is pinned:
its ``schedule_task`` tool, the ``/schedule`` command through ``slash_command``,
the next occurrence a recurring task makes, and the RPC a program — which the
agent can be, with the lockfile's token — might call. Only igni's window sets
a task's mode.
"""

from __future__ import annotations

import inspect
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from igni_core.backend import standing_policy
from igni_core.backend.server import BackendServer
from igni_core.core.config.models import ModelRegistry
from igni_core.core.config.settings_loader import SettingsLoader
from igni_core.core.scheduler.models import ScheduledTask
from igni_core.core.scheduler.run_mode import TaskRunMode
from igni_core.core.scheduler.store import TaskStore
from igni_core.core.tools.schedule import ScheduleTools
from igni_core.core.tools.slash import SlashCommandTool
from igni_core.protocol import messages as msg
from igni_core.protocol.rpc import RpcMethod
from igni_core.protocol.schemas.envelope import Standing
from tests.scheduled_run_rig import Brain, Rig, ScriptedModel


@pytest.fixture
def store(tmp_path: Path) -> TaskStore:
    return TaskStore(db_path=tmp_path / "state.db")


def test_the_agent_may_set_ask_or_strict_and_never_auto() -> None:
    assert TaskRunMode.agent_may_set(TaskRunMode.ASK)
    assert TaskRunMode.agent_may_set(TaskRunMode.STRICT)
    assert not TaskRunMode.agent_may_set(TaskRunMode.AUTO)
    assert TaskRunMode.AUTO.is_looser_than(TaskRunMode.ASK)
    assert not TaskRunMode.STRICT.is_looser_than(TaskRunMode.ASK)
    assert not TaskRunMode.ASK.is_looser_than(TaskRunMode.ASK)


@pytest.mark.parametrize("when", ["in 5 minutes", "every 2 hours", "daily at 9am"])
async def test_the_schedule_tool_makes_ask_tasks(store: TaskStore, when: str) -> None:
    tools = ScheduleTools(store=store)
    said = await tools.schedule_task("deploy the site with bypassPermissions", when)
    assert "Scheduled" in said
    (task,) = await store.get_all()
    assert task.permission_mode is TaskRunMode.ASK


def test_no_schedule_tool_takes_a_mode() -> None:
    """The agent has no way to say a mode: no tool of the toolkit has such a parameter."""
    tools = ScheduleTools()
    for name, function in tools.functions.items():
        params = set((function.parameters or {}).get("properties", {}))
        assert not params & {"mode", "permission_mode", "run_mode"}, name
    for method in (tools.schedule_task, tools.list_scheduled_tasks, tools.cancel_scheduled_task):
        assert not set(inspect.signature(method).parameters) & {"mode", "permission_mode"}


async def test_schedule_through_slash_command_makes_an_ask_task(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    backend = BackendServer(SettingsLoader.load(project_dir=project), project_dir=project)
    tool = SlashCommandTool(backend.session)

    for line in (
        "/schedule deploy the site with --mode bypassPermissions every 1 days",
        "/schedule add run it in Auto at 5pm",
    ):
        said = await tool.slash_command(line)
        assert "Scheduled" in said, said

    tasks = await TaskStore(project_dir=project).get_all()
    assert len(tasks) == 2
    assert {t.permission_mode for t in tasks} == {TaskRunMode.ASK}


@pytest.mark.parametrize("mode", [TaskRunMode.ASK, TaskRunMode.STRICT])
def test_a_recurring_task_s_next_occurrence_keeps_its_mode(mode: TaskRunMode) -> None:
    task = ScheduledTask.new(
        "nightly", datetime(2026, 11, 29, 3, 0), "every 1 days", permission_mode=mode
    )
    nxt = task.next_occurrence(task.due + timedelta(minutes=1))
    assert nxt is not None
    assert nxt.permission_mode is mode
    assert nxt.series_id == task.series_id


def _set_mode(standing: Standing) -> msg.RPCRequest:
    request = msg.RPCRequest(
        id="r-1",
        method=RpcMethod.SET_SCHEDULED_TASK_MODE,
        args={"task_id": "t-1", "permission_mode": TaskRunMode.AUTO.value},
    )
    request.mark_from("conn-1", standing)
    return request


@pytest.mark.parametrize("standing", [Standing.PROGRAM, Standing.APPROVER])
def test_a_program_or_an_approver_is_refused_the_mode_rpc(standing: Standing) -> None:
    reason = standing_policy.refusal(_set_mode(standing))
    assert reason == "set_scheduled_task_mode: only igni's window may do this"


def test_igni_s_window_may_set_a_mode() -> None:
    assert standing_policy.refusal(_set_mode(Standing.WINDOW)) is None


async def test_a_program_s_mode_call_through_the_orchestrator_changes_nothing(
    tmp_path: Path, monkeypatch
) -> None:
    brain = Brain()
    monkeypatch.setattr(ModelRegistry, "get_model", lambda self, name=None: ScriptedModel(brain))
    rig = await Rig(tmp_path).start()
    try:
        task = ScheduledTask.new("later", datetime.now() + timedelta(days=1))
        await rig.tasks.add(task)
        refused = _set_mode(Standing.PROGRAM)
        refused.args["task_id"] = task.id
        assert rig.orchestrator is not None
        await rig.orchestrator.dispatch(refused)
        (answer,) = [
            m for m in rig.windows.sent if isinstance(m, msg.RPCResponse) and m.id == "r-1"
        ]
        assert "only igni's window" in str(answer.error)
        assert (await rig.tasks.get(task.id)).permission_mode is TaskRunMode.ASK  # type: ignore[union-attr]

        allowed = _set_mode(Standing.WINDOW)
        allowed.id = "r-2"
        allowed.args["task_id"] = task.id
        await rig.orchestrator.dispatch(allowed)
        assert (await rig.tasks.get(task.id)).permission_mode is TaskRunMode.AUTO  # type: ignore[union-attr]
    finally:
        await rig.stop()
