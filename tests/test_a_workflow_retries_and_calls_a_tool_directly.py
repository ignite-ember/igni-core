"""A workflow run is tried again from the top, an ``agent()`` call with ``retries`` is
tried again when it failed, and ``tool()`` calls one tool without a model turn.

The runs here are real: the backend the app builds (``scheduled_run_rig``), a
real ``node`` running ``workflow_runtime.mjs``, and the session's own tools
and permission policy. Only the language model is a script.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from igni_core.backend.schemas_workflow_runs import (
    WorkflowEventsRequest,
    WorkflowRetryRequest,
    WorkflowRunDetail,
)
from igni_core.backend.schemas_workflows import WorkflowRunRequest
from igni_core.backend.workflow_runner import WorkflowRunner
from igni_core.core.config.models import ModelRegistry
from tests.scheduled_run_rig import Brain, Rig, ScriptedModel, calm_safety_model, eventually

pytestmark = pytest.mark.needs_node

SCRIPTS = {
    "broken": 'throw new Error("the source was down")\n',
    "tally": "return { total: args.items.reduce((a, b) => a + b, 0) }\n",
    "reader": 'return await tool("read_document", { path: "audit.csv" })\n',
    "shell": 'return await tool("run_shell_command", { command: "echo hi" })\n',
    "ghost": 'return await tool("mcp_nowhere_list", {})\n',
    "waits": "await new Promise((resolve) => setTimeout(resolve, 5000))\nreturn 1\n",
}


@pytest.fixture
def brain(monkeypatch: pytest.MonkeyPatch) -> Brain:
    brain = Brain()
    monkeypatch.setattr(ModelRegistry, "get_model", lambda self, name=None: ScriptedModel(brain))
    monkeypatch.setattr(ModelRegistry, "get_context_window", lambda self, name=None: 200_000)
    calm_safety_model(monkeypatch)
    return brain


@pytest.fixture
async def rig(tmp_path: Path, brain: Brain):
    rig = Rig(tmp_path)
    folder = rig.project / ".igni" / "workflows"
    folder.mkdir(parents=True)
    for name, body in SCRIPTS.items():
        (folder / f"{name}.mjs").write_text(
            f'export const meta = {{ name: "{name}", description: "{name}" }}\n{body}'
        )
    (rig.project / "audit.csv").write_text("item,day\naudit,Friday\n")
    await rig.start()
    try:
        yield rig
    finally:
        await rig.stop()


def _runner(rig: Rig) -> WorkflowRunner:
    runner = rig.runtime(rig.backend.session_id).workflows
    assert runner is not None
    return runner


async def _ended(rig: Rig, workflow_run_id: str) -> WorkflowRunDetail:
    runner = _runner(rig)

    async def done() -> WorkflowRunDetail | None:
        detail = runner.read_run(session=rig.backend.session, workflow_run_id=workflow_run_id)
        return detail if detail.state not in ("running", "cancelling") else None

    return await eventually(done)


async def _run(rig: Rig, name: str, **args: Any) -> WorkflowRunDetail:
    started = await _runner(rig).run(
        request=WorkflowRunRequest(name=name, args=args), session=rig.backend.session
    )
    assert started.ok, started.reason
    return await _ended(rig, started.workflow_run_id)


# ── Trying a run again ───────────────────────────────────────────


async def test_a_failed_run_is_tried_again_with_its_input_and_names_the_run_it_follows(
    rig: Rig,
) -> None:
    failed = await _run(rig, "broken", note="x")
    assert failed.state == "failed"

    again = await _runner(rig).retry(
        request=WorkflowRetryRequest(workflow_run_id=failed.workflow_run_id),
        session=rig.backend.session,
    )

    assert again.ok and again.workflow_run_id != failed.workflow_run_id
    detail = await _ended(rig, again.workflow_run_id)
    assert (detail.name, detail.args, detail.retry_of) == (
        "broken",
        {"note": "x"},
        failed.workflow_run_id,
    )
    listed = {r.workflow_run_id: r for r in _runner(rig).list_runs(session=rig.backend.session)}
    assert listed[again.workflow_run_id].retry_of == failed.workflow_run_id
    assert listed[failed.workflow_run_id].retry_of == ""


async def test_a_completed_or_running_run_is_not_tried_again(rig: Rig) -> None:
    done = await _run(rig, "tally", items=[1, 2])
    assert done.state == "completed"
    with pytest.raises(ValueError, match="is completed"):
        await _runner(rig).retry(
            request=WorkflowRetryRequest(workflow_run_id=done.workflow_run_id),
            session=rig.backend.session,
        )

    started = await _runner(rig).run(
        request=WorkflowRunRequest(name="waits"), session=rig.backend.session
    )
    with pytest.raises(ValueError, match="is running"):
        await _runner(rig).retry(
            request=WorkflowRetryRequest(workflow_run_id=started.workflow_run_id),
            session=rig.backend.session,
        )
    await _runner(rig).cancel(started.workflow_run_id)
    cancelled = await _ended(rig, started.workflow_run_id)
    assert cancelled.state == "cancelled"
    again = await _runner(rig).retry(
        request=WorkflowRetryRequest(workflow_run_id=started.workflow_run_id),
        session=rig.backend.session,
    )
    assert again.ok
    await _runner(rig).cancel(again.workflow_run_id)


async def test_an_unknown_run_is_not_found(rig: Rig) -> None:
    with pytest.raises(LookupError):
        await _runner(rig).retry(
            request=WorkflowRetryRequest(workflow_run_id="wf_nope"), session=rig.backend.session
        )


# ── tool() ───────────────────────────────────────────────────────


def _auto(rig: Rig) -> None:
    """The session in Auto, so a read runs without anyone asked (asking is the unit tests')."""
    rig.backend.session.mode.set_permission_mode("bypassPermissions")


async def test_tool_reads_a_document_without_a_model_turn(rig: Rig, brain: Brain) -> None:
    _auto(rig)
    asked_before = len(brain.prompts)

    detail = await _run(rig, "reader")

    assert detail.state == "completed", detail.error
    assert "Friday" in str(detail.result)
    assert len(brain.prompts) == asked_before, "no model turn was taken"


async def test_tool_refuses_what_is_an_agents_job(rig: Rig) -> None:
    detail = await _run(rig, "shell")

    assert detail.state == "failed"
    assert "'run_shell_command' is for an agent: use agent()" in detail.error
    assert not (rig.project / "hi").exists()


async def test_tool_says_when_the_session_has_no_such_tool(rig: Rig) -> None:
    detail = await _run(rig, "ghost")

    assert detail.state == "failed"
    assert "no tool 'mcp_nowhere_list' in this session" in detail.error


async def test_the_runs_record_keeps_each_tool_call(rig: Rig) -> None:
    _auto(rig)
    started = await _runner(rig).run(
        request=WorkflowRunRequest(name="reader"), session=rig.backend.session
    )
    await _ended(rig, started.workflow_run_id)

    page = _runner(rig).read_events(
        session=rig.backend.session,
        request=WorkflowEventsRequest(workflow_run_id=started.workflow_run_id),
    )
    kinds = [e.type for e in page.events]
    assert "tool_started" in kinds and "tool_completed" in kinds
    assert "tool_request" not in kinds
    (completed,) = [e for e in page.events if e.type == "tool_completed"]
    assert completed.payload["status"] == "completed"
