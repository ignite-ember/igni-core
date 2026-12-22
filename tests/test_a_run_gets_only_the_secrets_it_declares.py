"""A workflow run or a scheduled task that names its secrets gets only those in its shell commands.

The VM holds every secret its group, app, profile and space give it. A run that
declares ``secrets`` sees only those names in every shell command it makes, its
agents' and a resumed turn's too; one that declares none sees all of them, as
before. A name the VM does not hold refuses the run and says which, never a
value. The names a run got are recorded with it; a retry keeps them.

The runs here are real (``scheduled_run_rig``): a real backend, ``node`` running
the workflow, the session's own shell. Only the language model is a script.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from agno.models.message import Message
from agno.models.response import ModelResponse
from pydantic import ValidationError

from igni_core.backend.schemas_workflow_runs import WorkflowRetryRequest, WorkflowRunDetail
from igni_core.backend.schemas_workflows import WorkflowRunRequest
from igni_core.backend.workflow_run_fold import WorkflowRunFold
from igni_core.backend.workflow_runner import WorkflowRunner
from igni_core.core.config.models import ModelRegistry
from igni_core.core.mcp.header_values import ResolvedHeaders
from igni_core.core.run_context import run_session
from igni_core.core.scheduler.db_models import ScheduledTaskModel
from igni_core.core.scheduler.models import ScheduledTask
from igni_core.core.scheduler.run_db_models import ScheduledRunModel
from igni_core.core.scheduler.run_mode import TaskRunMode
from igni_core.core.scheduler.run_outcome import RunOutcome
from igni_core.core.scheduler.run_record import ScheduledRun
from igni_core.core.scheduler.task_spec import ScheduledTaskSpec
from igni_core.core.scheduler.task_zone import TaskTimeZone
from igni_core.core.shell_secrets.holder import ShellSecrets
from igni_core.core.shell_secrets.schemas import ShellSecret
from igni_core.core.shell_secrets.scope import SecretScope
from igni_core.core.tools.process_supervisor import ProcessSupervisor
from igni_core.core.tools.shell import IgniShellTools
from igni_core.protocol import messages as msg
from tests.scheduled_run_rig import Rig, ScriptedModel, calm_safety_model, eventually

A, B = "alpha-value-1", "bravo-value-2"
#: What a shell command prints of the two secrets, written to a file so no mask hides it.
DUMP = 'printf "%s %s" "${QA_A:-none}" "${QA_B:-none}" > seen.txt'


@pytest.fixture(autouse=True)
def held() -> Iterator[None]:
    ShellSecrets.replace([ShellSecret(name="QA_A", value=A), ShellSecret(name="QA_B", value=B)])
    yield
    ShellSecrets.replace([])


# ── What a shell command sees ────────────────────────────────────


def test_with_no_run_declaring_any_every_held_secret_is_there() -> None:
    assert ShellSecrets.environment() == {"QA_A": A, "QA_B": B}


def test_a_run_that_names_one_gets_that_one() -> None:
    with SecretScope.for_run(["QA_A"]):
        assert ShellSecrets.environment() == {"QA_A": A}
    assert ShellSecrets.environment() == {"QA_A": A, "QA_B": B}


def test_a_run_that_names_none_gets_none() -> None:
    with SecretScope.for_run([]):
        assert ShellSecrets.environment() == {}


def test_a_run_that_declares_nothing_leaves_the_scope_as_it_is() -> None:
    with SecretScope.for_run(["QA_B"]), SecretScope.for_run(None):
        assert ShellSecrets.environment() == {"QA_B": B}


def test_a_bound_session_holds_its_turns_and_a_run_inside_it_wins() -> None:
    SecretScope.bind_session("run-session", ["QA_A"])
    try:
        with run_session("run-session"):
            assert ShellSecrets.environment() == {"QA_A": A}
            with SecretScope.for_run(["QA_B"]):
                assert ShellSecrets.environment() == {"QA_B": B}
        with run_session("another-session"):
            assert ShellSecrets.environment() == {"QA_A": A, "QA_B": B}
    finally:
        SecretScope.bind_session("run-session", None)
    with run_session("run-session"):
        assert ShellSecrets.environment() == {"QA_A": A, "QA_B": B}


def test_masking_still_covers_every_held_value() -> None:
    with SecretScope.for_run(["QA_A"]):
        assert ShellSecrets.mask(f"{A} {B}") == "[secret:QA_A] [secret:QA_B]"


def test_an_mcp_header_names_any_held_secret_whatever_run_connects() -> None:
    with SecretScope.for_run([]):
        resolved = ResolvedHeaders.of({"Authorization": "Bearer ${secret:QA_B}"})
    assert resolved.refusal == ""
    assert resolved.values == {"Authorization": f"Bearer {B}"}


def test_the_names_the_vm_does_not_hold_are_said() -> None:
    assert ShellSecrets.missing(["QA_B", "QA_Z", "QA_Y", "QA_Z"]) == ["QA_Y", "QA_Z"]
    assert ShellSecrets.missing([]) == []


async def test_a_shell_command_inside_a_run_sees_only_its_names(tmp_path: Path) -> None:
    shell = IgniShellTools(base_dir=tmp_path, supervisor=ProcessSupervisor())

    with SecretScope.for_run(["QA_B"]):
        await shell.run_shell_command(DUMP)

    assert (tmp_path / "seen.txt").read_text() == f"none {B}"


# ── A task and its runs keep the names ───────────────────────────


def _task(**kw: Any) -> ScheduledTask:
    return ScheduledTask.new("Nightly", datetime(2026, 12, 22, 9), "every 1 days", retries=2, **kw)


def test_a_task_keeps_its_names_through_the_store_its_next_time_and_its_retry() -> None:
    task = _task(secrets=["QA_A"])

    read_back = ScheduledTaskModel.from_task(task).to_task()
    assert read_back is not None and read_back.secrets == ["QA_A"]
    following = task.next_occurrence(task.due)
    retry = task.retry("run-1", task.due)
    assert following is not None and following.secrets == ["QA_A"]
    assert retry is not None and retry.secrets == ["QA_A"]


def test_a_task_declaring_none_and_one_declaring_nothing_stay_apart_in_the_store() -> None:
    nothing = ScheduledTaskModel.from_task(_task()).to_task()
    none = ScheduledTaskModel.from_task(_task(secrets=[])).to_task()
    assert nothing is not None and nothing.secrets is None
    assert none is not None and none.secrets == []


def test_a_run_record_keeps_the_names_it_got() -> None:
    run = ScheduledRun.fire(
        task_id="t",
        occurrence_id="t",
        session_id="s",
        title="x",
        mode=TaskRunMode.ASK,
        secrets=["QA_B"],
    )
    read_back = ScheduledRunModel.from_run(run).to_run()
    assert read_back is not None and read_back.secrets == ["QA_B"]


def test_a_spec_gives_its_names_to_the_task() -> None:
    spec = ScheduledTaskSpec(description="Nightly", when="daily at 9am", secrets=["QA_A"])
    assert spec.to_task(TaskTimeZone.named("UTC")).secrets == ["QA_A"]


@pytest.mark.parametrize("name", ["", "QA-A", "1QA", "QA A", "QA=x"])
def test_a_name_that_is_no_environment_variable_name_is_refused(name: str) -> None:
    with pytest.raises(ValidationError):
        ScheduledTaskSpec(description="Nightly", when="daily at 9am", secrets=[name])
    with pytest.raises(ValidationError):
        WorkflowRunRequest(name="dump", secrets=[name])


def test_a_runs_record_reads_its_names_back() -> None:
    from igni_core.backend.schemas_workflow_events import WorkflowEventRecord

    fold = WorkflowRunFold("wf_1", "dump")
    fold.add(
        WorkflowEventRecord(
            type="workflow_started",
            workflow_run_id="wf_1",
            name="dump",
            seq=0,
            run_seq=1,
            ts=1,
            payload={"args": {}, "retry_of": None, "secrets": ["QA_A"]},
        )
    )
    assert fold.detail(None).secrets == ["QA_A"]
    declared_nothing = WorkflowRunFold("wf_2", "dump")
    declared_nothing.add(
        WorkflowEventRecord(
            type="workflow_started",
            workflow_run_id="wf_2",
            name="dump",
            seq=0,
            run_seq=1,
            ts=1,
            payload={"args": {}, "secrets": None},
        )
    )
    assert declared_nothing.detail(None).secrets is None


# ── Real runs ────────────────────────────────────────────────────


class DumpBrain:
    """A prompt naming ``envdump`` writes what the shell sees of the two secrets."""

    def __init__(self) -> None:
        self.prompts: list[str] = []

    async def answer(self, messages: list[Message]) -> ModelResponse:
        last = messages[-1]
        if last.role == "user" and "Title:" in str(last.content):
            return ModelResponse(role="assistant", content="A title")
        if last.role == "user" and "envdump" in str(last.content):
            self.prompts.append(str(last.content))
            return ModelResponse(
                role="assistant",
                tool_calls=[
                    {
                        "id": "dump-1",
                        "type": "function",
                        "function": {
                            "name": "run_shell_command",
                            "arguments": json.dumps({"command": DUMP}),
                        },
                    }
                ],
            )
        return ModelResponse(role="assistant", content="Done.")


@pytest.fixture
def brain(monkeypatch: pytest.MonkeyPatch) -> DumpBrain:
    brain = DumpBrain()
    monkeypatch.setattr(ModelRegistry, "get_model", lambda self, name=None: ScriptedModel(brain))  # type: ignore[arg-type]
    monkeypatch.setattr(ModelRegistry, "get_context_window", lambda self, name=None: 200_000)
    calm_safety_model(monkeypatch)
    return brain


@pytest.fixture
async def rig(tmp_path: Path, brain: DumpBrain):
    rig = Rig(tmp_path)
    folder = rig.project / ".igni" / "workflows"
    folder.mkdir(parents=True)
    (folder / "dump.mjs").write_text(
        'export const meta = { name: "dump", description: "dump" }\nreturn await agent("envdump")\n'
    )
    (folder / "dumpb.mjs").write_text(
        'export const meta = { name: "dumpb", description: "dumpb", secrets: ["QA_B"] }\n'
        'return await agent("envdump")\n'
    )
    (folder / "broken.mjs").write_text(
        'export const meta = { name: "broken", description: "broken" }\nthrow new Error("down")\n'
    )
    await rig.start()
    try:
        yield rig
    finally:
        await rig.stop()


def _runner(rig: Rig) -> WorkflowRunner:
    runner = rig.runtime(rig.backend.session_id).workflows
    assert runner is not None
    return runner


def _seen(rig: Rig) -> str:
    return (rig.project / "seen.txt").read_text()


async def _ran(rig: Rig, request: WorkflowRunRequest) -> WorkflowRunDetail:
    rig.backend.session.mode.set_permission_mode("bypassPermissions")
    (rig.project / "seen.txt").unlink(missing_ok=True)
    started = await _runner(rig).run(request=request, session=rig.backend.session)
    assert started.ok, started.reason
    runner = _runner(rig)

    async def done() -> WorkflowRunDetail | None:
        detail = runner.read_run(
            session=rig.backend.session, workflow_run_id=started.workflow_run_id
        )
        return detail if detail.state not in ("running", "cancelling") else None

    return await eventually(done)


@pytest.mark.needs_node
async def test_a_workflows_agents_shell_gets_only_the_names_the_run_gives(rig: Rig) -> None:
    detail = await _ran(rig, WorkflowRunRequest(name="dump", secrets=["QA_A"]))

    assert detail.state == "completed", detail.error
    assert _seen(rig) == f"{A} none"
    assert detail.secrets == ["QA_A"]


@pytest.mark.needs_node
async def test_a_workflow_run_declaring_nothing_gets_every_secret(rig: Rig) -> None:
    detail = await _ran(rig, WorkflowRunRequest(name="dump"))

    assert detail.state == "completed", detail.error
    assert _seen(rig) == f"{A} {B}"
    assert detail.secrets is None


@pytest.mark.needs_node
async def test_a_workflows_own_names_apply_unless_the_start_gives_others(rig: Rig) -> None:
    own = await _ran(rig, WorkflowRunRequest(name="dumpb"))
    assert own.state == "completed", own.error
    assert _seen(rig) == f"none {B}" and own.secrets == ["QA_B"]

    none = await _ran(rig, WorkflowRunRequest(name="dumpb", secrets=[]))
    assert none.state == "completed", none.error
    assert _seen(rig) == "none none" and none.secrets == []


@pytest.mark.needs_node
async def test_a_workflow_naming_a_secret_the_vm_lacks_does_not_start(rig: Rig) -> None:
    started = await _runner(rig).run(
        request=WorkflowRunRequest(name="dump", secrets=["QA_A", "QA_GONE"]),
        session=rig.backend.session,
    )

    assert not started.ok and started.failure == "secrets_missing"
    assert started.reason == "the run names secrets this VM does not hold: QA_GONE"
    with pytest.raises(ValueError, match="QA_GONE"):
        started.to_response()


@pytest.mark.needs_node
async def test_a_retry_keeps_the_names_of_the_run_it_follows(rig: Rig) -> None:
    failed = await _ran(rig, WorkflowRunRequest(name="broken", secrets=["QA_B"]))
    assert failed.state == "failed" and failed.secrets == ["QA_B"]

    again = await _runner(rig).retry(
        request=WorkflowRetryRequest(workflow_run_id=failed.workflow_run_id),
        session=rig.backend.session,
    )
    assert again.ok
    runner = _runner(rig)

    async def ended() -> WorkflowRunDetail | None:
        detail = runner.read_run(session=rig.backend.session, workflow_run_id=again.workflow_run_id)
        return detail if detail.state == "failed" else None

    detail = await eventually(ended)
    assert detail.retry_of == failed.workflow_run_id
    assert detail.secrets == ["QA_B"]


async def _task_run(rig: Rig, mode: TaskRunMode, **kw: Any) -> ScheduledTask:
    (rig.project / "seen.txt").unlink(missing_ok=True)
    task = ScheduledTask.new(
        "envdump please", datetime.now() - timedelta(seconds=1), permission_mode=mode, **kw
    )
    await rig.tasks.add(task)
    return task


async def test_a_scheduled_tasks_run_gets_only_its_names_and_records_them(rig: Rig) -> None:
    task = await _task_run(rig, TaskRunMode.AUTO, secrets=["QA_B"])

    run = await rig.run_of(task)

    assert _seen(rig) == f"none {B}"
    assert run.secrets == ["QA_B"]


async def test_a_turn_resumed_after_its_approval_is_still_held_to_the_names(rig: Rig) -> None:
    task = await _task_run(rig, TaskRunMode.ASK, secrets=["QA_A"])

    waiting = await rig.run_of(task, RunOutcome.WAITING)
    (req_id,) = rig.waiting(waiting.session_id)
    answer = msg.HITLResponse(
        id="h-1", requirement_id=req_id, action="confirm", session_id=waiting.session_id
    )
    await asyncio.wait_for(rig.send(answer), 20)

    await rig.run_of(task)
    assert _seen(rig) == f"{A} none"


async def test_a_scheduled_task_naming_a_secret_the_vm_lacks_fails_saying_which(rig: Rig) -> None:
    task = await _task_run(rig, TaskRunMode.AUTO, secrets=["QA_GONE"])

    run = await rig.run_of(task, RunOutcome.FAILED)

    assert run.detail == "The task names secrets this VM does not hold: QA_GONE."
    assert not (rig.project / "seen.txt").exists()
    assert A not in run.detail and B not in run.detail


@pytest.mark.needs_node
async def test_a_scheduled_workflow_gets_the_tasks_names(rig: Rig) -> None:
    rig.backend.session.mode.set_permission_mode("bypassPermissions")
    task = await _task_run(rig, TaskRunMode.AUTO, workflow="dump", secrets=["QA_A"])

    run = await rig.run_of(task)

    assert _seen(rig) == f"{A} none"
    assert run.secrets == ["QA_A"]


async def test_a_run_still_waiting_when_igni_restarts_is_held_to_its_names_again(
    rig: Rig,
) -> None:
    from igni_core.backend.pool_scheduled_runs import PoolScheduledRuns

    waiting = ScheduledRun.fire(
        task_id="t",
        occurrence_id="t",
        session_id="s-waiting",
        title="x",
        mode=TaskRunMode.ASK,
        secrets=["QA_B"],
    ).model_copy(update={"outcome": RunOutcome.WAITING})
    working = ScheduledRun.fire(
        task_id="t",
        occurrence_id="t",
        session_id="s-working",
        title="x",
        mode=TaskRunMode.ASK,
        secrets=["QA_A"],
    )
    await rig.log.save(waiting)
    await rig.log.save(working)
    assert rig.orchestrator is not None
    try:
        await PoolScheduledRuns(
            orchestrator=rig.orchestrator, backend=rig.backend
        ).adopt_unsettled()

        assert SecretScope.of_session("s-waiting") == frozenset({"QA_B"})
        assert SecretScope.of_session("s-working") is None, "a failed run holds nothing"
    finally:
        SecretScope.bind_session("s-waiting", None)


async def test_the_names_a_run_may_declare_are_listed_without_a_value(rig: Rig) -> None:
    from igni_core.backend.rpc_binding import NoArgs
    from igni_core.backend.rpc_handlers.scheduler import SecretNames
    from igni_core.protocol.rpc import RpcMethod

    table = rig.runtime(rig.backend.session_id).rpc_table
    answer = await table[RpcMethod.LIST_SECRET_NAMES](NoArgs())

    assert answer == SecretNames(names=["QA_A", "QA_B"])
    assert A not in answer.model_dump_json() and B not in answer.model_dump_json()
