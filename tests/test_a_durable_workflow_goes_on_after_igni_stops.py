"""A durable workflow goes on from its last finished step, wherever igni stopped.

A workflow kept no checkpoint: a restart, or a VM put away, ended every run,
and trying again started from the top and did everything twice. A workflow
that says ``meta.durable`` is kept step by step, and replayed to continue.

Every test here runs the real Node runtime over the real store, on SQLite and
on PostgreSQL. Only the agent and the tool are the test's own.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from igni_core.backend.schemas_workflow_runs import WorkflowResumeRequest, WorkflowStepDecision
from igni_core.backend.schemas_workflows import WorkflowCancelOutcome, WorkflowRunRequest
from igni_core.core.config.group_policy.gate import RunGate
from igni_core.core.db.urls import DatabaseUrl
from igni_core.core.workflows import records
from igni_core.core.workflows.records import DurableRunState, StepState
from tests.durable_workflows import Igni, Project, never, until

pytestmark = pytest.mark.needs_node

REVIEW = """
phase('Draft')
const draft = await agent('draft', { label: 'drafting' })
phase('Check')
const [facts, tone] = await parallel([
  () => agent('facts'),
  () => agent('tone'),
])
const at = new Date().toISOString() + Math.random()
const last = await agent('final ' + at)
await tool('mcp_records_file', { draft, at }, { key: 'file' })
log('done ' + at)
return { draft, facts, tone, last, at }
"""


@pytest.fixture
def project(database_url: DatabaseUrl, tmp_path: Path) -> Project:
    return Project(database_url, tmp_path / "project")


def _resume(run_id: str, **steps: Any) -> WorkflowResumeRequest:
    return WorkflowResumeRequest(
        workflow_run_id=run_id,
        steps=[
            WorkflowStepDecision(step=step, action="rerun")
            if said == "rerun"
            else WorkflowStepDecision(step=step, action="finished", result=said)
            for step, said in steps.items()
        ],
    )


async def _continue(igni: Igni, run_id: str) -> None:
    """What igni does when it starts."""
    await igni.keeper.look()
    await igni.rests(run_id)


# ── Killed ────────────────────────────────────────────────────────


@pytest.mark.parametrize("finished", [1, 2, 3, 4])
async def test_killed_between_steps_the_finished_ones_are_not_worked_again(
    project: Project, finished: int
) -> None:
    project.script("review", REVIEW.replace("agent('", "agent('").replace("{ label", "{ label"))
    igni = project.igni()
    kept = igni.store.finish
    count = 0

    async def dies_after(*args: Any, **kwargs: Any) -> Any:
        nonlocal count
        outcome = await kept(*args, **kwargs)
        count += 1
        if count >= finished:
            # The result is kept, and the script never hears of it.
            await asyncio.Event().wait()
        return outcome

    igni.store.finish = dies_after  # type: ignore[method-assign]
    run_id = await igni.start("review")
    await until(lambda: count >= finished)
    steps = {step.name for step in await igni.store.steps(run_id) if step.state.has_outcome}
    await igni.dies()
    before = list(project.work.prompts)

    again = project.igni()
    # Every step was finished or not begun, but for a lane's: worked twice at most by decision.
    cut_off = [s for s in await again.store.steps(run_id) if s.state is StepState.STARTED]
    await _continue(again, run_id)
    if cut_off:
        assert again.read(run_id).state == "needs_attention"
        await again.runner.resume(
            request=_resume(run_id, **{s.name: "rerun" for s in cut_off}), session=again.chat()
        )
        await again.rests(run_id)

    run = again.read(run_id)
    assert run.state == "completed", run.error
    assert (await again.store.get(run_id)).state is DurableRunState.COMPLETED
    after = project.work.prompts[len(before) :]
    done = {"root/0": "draft", "root/1.lane0/0": "facts", "root/1.lane1/0": "tone"}
    assert not {done[name] for name in steps if name in done} & set(after)
    assert len(project.work.tool_calls) == 1
    assert run.result["draft"] == "<draft>"


async def test_a_replay_sees_the_time_and_the_chance_of_the_first_run(project: Project) -> None:
    project.script("review", REVIEW)
    project.work.answers["<never>"] = never
    igni = project.igni()
    kept = igni.store.begin

    async def dies_at_the_tool(run_id: str, claim: int, step: Any) -> None:
        if step.name == "file":
            await asyncio.Event().wait()
        await kept(run_id, claim, step)

    igni.store.begin = dies_at_the_tool  # type: ignore[method-assign]
    run_id = await igni.start("review")
    await until(lambda: any(p.startswith("final") for p in project.work.prompts))
    await until(lambda: any(r.type == "tool_started" for r in igni.records(run_id)))
    await igni.dies()
    [final] = [p for p in project.work.prompts if p.startswith("final")]

    again = project.igni()
    await _continue(again, run_id)

    run = again.read(run_id)
    assert run.state == "completed", run.error
    assert "final " + run.result["at"] == final
    assert project.work.prompts.count(final) == 1


async def test_a_step_igni_died_during_waits_for_a_person_and_is_not_worked_by_itself(
    project: Project,
) -> None:
    project.script("one", "return await tool('mcp_records_file', {n: 1}, {key: 'file'})")
    igni = project.igni()
    run_id = await igni.start("one")
    # The tool did its work; igni dies before it knew.
    igni.store.finish = lambda *a, **k: never()  # type: ignore[method-assign]
    await until(lambda: project.work.tool_calls)
    await igni.dies()

    again = project.igni()
    await _continue(again, run_id)
    await again.keeper.look()

    run = again.read(run_id)
    assert run.state == "needs_attention"
    assert [(s.name, s.kind) for s in run.uncertain] == [("file", "tool")]
    assert len(project.work.tool_calls) == 1

    with pytest.raises(ValueError, match="igni stopped during file"):
        await again.runner.resume(request=_resume(run_id), session=again.chat())
    with pytest.raises(ValueError, match="no undecided step other"):
        await again.runner.resume(
            request=_resume(run_id, file="rerun", other="rerun"), session=again.chat()
        )


async def test_the_person_says_what_the_cut_off_step_came_to(project: Project) -> None:
    project.script("one", "return await tool('mcp_records_file', {n: 1}, {key: 'file'})")
    igni = project.igni()
    igni.store.finish = lambda *a, **k: never()  # type: ignore[method-assign]
    run_id = await igni.start("one")
    await until(lambda: project.work.tool_calls)
    await igni.dies()
    again = project.igni()
    await _continue(again, run_id)

    await again.runner.resume(request=_resume(run_id, file="receipt 7"), session=again.chat())
    run = await again.rests(run_id)

    assert (run.state, run.result, run.uncertain) == ("completed", "receipt 7", [])
    assert len(project.work.tool_calls) == 1


async def test_a_step_that_may_be_repeated_is_and_its_first_try_is_forgotten(
    project: Project,
) -> None:
    project.script("one", "return await agent('look', {key: 'look', onInterrupted: 'rerun'})")
    project.work.answers["look"] = never
    igni = project.igni()
    run_id = await igni.start("one")
    await until(lambda: project.work.prompts)
    await igni.dies()

    project.work.answers["look"] = "seen"
    again = project.igni()
    await _continue(again, run_id)

    run = again.read(run_id)
    assert (run.state, run.result) == ("completed", "seen")
    assert project.work.run_ids == [f"{run_id}:look", f"{run_id}:look#2"]
    assert project.work.deleted_runs == [f"{run_id}:look"]
    assert [(call.id, call.state) for call in run.agent_calls] == [
        ("look", "failed"),
        ("look#2", "completed"),
    ]


async def test_a_step_that_keeps_taking_igni_down_ends_up_with_a_person(project: Project) -> None:
    project.script("one", "return await agent('look', {key: 'look', onInterrupted: 'rerun'})")
    project.work.answers["look"] = never
    igni = project.igni()
    run_id = await igni.start("one")
    for tries in range(1, records.MAX_ATTEMPTS + 1):
        await until(lambda: len(project.work.prompts) == tries)  # noqa: B023 — awaited here
        await igni.dies()
        igni = project.igni()
        await igni.keeper.look()

    assert igni.read(run_id).state == "needs_attention"
    assert len(project.work.prompts) == records.MAX_ATTEMPTS


# ── Closed, failed, cancelled ─────────────────────────────────────


async def test_closing_igni_leaves_a_durable_run_to_go_on_and_ends_any_other(
    project: Project,
) -> None:
    body = "return await agent('look', {key: 'look', onInterrupted: 'rerun'})"
    project.script("kept", body)
    project.script("plain", body, meta="description: 'as ever'")
    project.work.answers["look"] = never
    igni = project.igni()
    kept, plain = await igni.start("kept"), await igni.start("plain")
    await until(lambda: len(project.work.prompts) == 2)

    await asyncio.wait_for(igni.runner.close(), timeout=8)

    assert igni.read(plain).state == "cancelled"
    assert not [r for r in igni.records(kept) if r.type.startswith("workflow_completed")]
    row = await igni.store.get(kept)
    assert (row.state, row.owner) == (DurableRunState.RUNNING, "")

    project.work.answers["look"] = "seen"
    again = project.igni()
    await _continue(again, kept)
    assert again.read(kept).result == "seen"


async def test_a_failed_run_goes_on_from_the_step_that_failed(project: Project) -> None:
    project.script("two", "const a = await agent('a')\nreturn a + await agent('b')")
    project.work.answers["b"] = RuntimeError("no network")
    igni = project.igni()
    run_id = await igni.start("two")
    failed = await igni.rests(run_id)
    assert failed.state == "failed"
    await igni.keeper.look()
    assert igni.read(run_id).state == "failed", "a failed run goes on when a person says so"

    project.work.answers["b"] = "<b>"
    await igni.runner.resume(request=_resume(run_id), session=igni.chat())
    run = await igni.rests(run_id)

    assert (run.state, run.result, run.error) == ("completed", "<a><b>", "")
    assert project.work.prompts == ["a", "b", "b"]
    seqs = [r.run_seq for r in igni.records(run_id)]
    assert seqs == list(range(1, len(seqs) + 1))
    assert [r.type for r in igni.records(run_id)].count("workflow_started") == 1


async def test_a_run_its_own_script_failed_is_not_continued(project: Project) -> None:
    project.script("bad", "await agent('a')\nthrow new Error('no such client')")
    igni = project.igni()
    run_id = await igni.start("bad")
    assert (await igni.rests(run_id)).error == "no such client"

    with pytest.raises(ValueError, match="failed in its own script"):
        await igni.runner.resume(request=_resume(run_id), session=igni.chat())


async def test_a_run_that_waits_for_a_person_can_be_cancelled(project: Project) -> None:
    project.script("one", "return await agent('look', {key: 'look'})")
    project.work.answers["look"] = never
    igni = project.igni()
    run_id = await igni.start("one")
    await until(lambda: project.work.prompts)
    await igni.dies()
    again = project.igni()
    await _continue(again, run_id)

    outcome = await again.runner.cancel(run_id, session=again.chat())

    assert outcome is WorkflowCancelOutcome.CANCELLED
    assert again.read(run_id).state == "cancelled"
    assert (await again.store.get(run_id)).state is DurableRunState.CANCELLED


async def test_cancelling_a_live_durable_run_ends_it_for_good(project: Project) -> None:
    project.script("one", "return await agent('look', {key: 'look', onInterrupted: 'rerun'})")
    project.work.answers["look"] = never
    igni = project.igni()
    run_id = await igni.start("one")
    await until(lambda: project.work.prompts)

    await igni.runner.cancel(run_id, session=igni.chat())
    await igni.rests(run_id)
    await igni.keeper.look()

    assert igni.read(run_id).state == "cancelled"
    assert (await igni.store.get(run_id)).state is DurableRunState.CANCELLED


# ── What a continued run is held to ───────────────────────────────


async def test_a_script_changed_since_the_start_does_not_reach_the_run(project: Project) -> None:
    project.script("one", "await agent('a')\nreturn 'old ' + await agent('b')")
    project.work.answers["b"] = RuntimeError("down")
    igni = project.igni()
    run_id = await igni.start("one")
    await igni.rests(run_id)

    project.script("one", "return 'new'")
    project.work.answers["b"] = "b"
    await igni.runner.resume(request=_resume(run_id), session=igni.chat())
    assert (await igni.rests(run_id)).result == "old b"

    fresh = await igni.start("one")
    assert (await igni.rests(fresh)).result == "new"


async def test_a_step_that_is_not_the_one_saved_stops_the_run(project: Project) -> None:
    project.script("one", "return await agent('a') + await agent('b')")
    project.work.answers["b"] = RuntimeError("down")
    igni = project.igni()
    run_id = await igni.start("one")
    await igni.rests(run_id)
    run = await igni.store.get(run_id)
    # What an igni that names or fingerprints steps otherwise would meet.
    steps = igni.store.steps

    async def otherwise(workflow_run_id: str) -> Any:
        return [
            s.model_copy(update={"fingerprint": "0"}) if s.name == "root/0" else s
            for s in await steps(workflow_run_id)
        ]

    igni.store.steps = otherwise  # type: ignore[method-assign]
    await igni.runner.resume(request=_resume(run_id), session=igni.chat())
    stopped = await igni.rests(run_id)

    assert stopped.state == "needs_attention"
    assert "'root/0'" in stopped.error
    assert project.work.prompts == ["a", "b"]
    assert run is not None


async def test_a_secret_the_vm_no_longer_holds_stops_the_run_by_its_name(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    project.script("one", "return await agent('look', {onInterrupted: 'rerun'})")
    project.work.answers["look"] = never
    held = ["API_KEY"]
    monkeypatch.setattr(
        "igni_core.backend.workflow_runner.ShellSecrets.missing",
        lambda names: [n for n in names if n not in held],
    )
    igni = project.igni()
    run_id = await igni.start("one", secrets=["API_KEY"])
    await until(lambda: project.work.prompts)
    await igni.dies()

    held.clear()
    again = project.igni()
    await _continue(again, run_id)

    run = again.read(run_id)
    assert run.state == "needs_attention"
    assert "API_KEY" in run.error


async def test_no_run_is_continued_while_no_run_may_start(project: Project) -> None:
    project.script("one", "return await agent('look', {onInterrupted: 'rerun'})")
    project.work.answers["look"] = never
    igni = project.igni()
    run_id = await igni.start("one")
    await until(lambda: project.work.prompts)
    await igni.dies()

    gate = RunGate()
    gate.close("group policy required and no verified pack")
    shut = project.igni(gate=gate)
    await shut.keeper.look()

    assert (await shut.store.get(run_id)).claim == 1
    assert len(project.work.prompts) == 1


async def test_a_result_too_large_to_keep_fails_its_step(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("igni_core.backend.workflow_checkpoint.MAX_RESULT_BYTES", 1000)
    project.script("one", "try { return await agent('a') } catch (e) { return e.message }")
    project.work.answers["a"] = "x" * 2000
    igni = project.igni()
    run_id = await igni.start("one")

    assert "save it to a file and return its path" in (await igni.rests(run_id)).result


async def test_what_could_not_be_saved_is_not_worked_and_not_told(project: Project) -> None:
    project.script("one", "return await agent('a')")
    igni = project.igni()

    async def full(*args: Any, **kwargs: Any) -> None:
        raise records_error("disk full")

    from igni_core.core.workflows.store import WorkflowSaveError as records_error

    igni.store.begin = full  # type: ignore[method-assign]
    run_id = await igni.start("one")
    run = await igni.rests(run_id)

    assert run.state == "needs_attention"
    assert "disk full" in run.error
    assert project.work.prompts == []


# ── Who has the run ───────────────────────────────────────────────


async def test_a_run_another_igni_took_over_is_left_alone_by_the_first(project: Project) -> None:
    project.script("one", "return await agent('look', {key: 'look', onInterrupted: 'rerun'})")
    release = asyncio.Event()

    async def slow() -> str:
        await release.wait()
        return "first"

    project.work.answers["look"] = slow
    first = project.igni()
    run_id = await first.start("one")
    await until(lambda: project.work.prompts)

    # A second igni that wrongly takes the first for gone.
    project.work.answers["look"] = "second"
    second = project.igni()
    await second.keeper.look()
    release.set()
    await second.rests(run_id)
    await first.rests(run_id)

    row = await second.store.get(run_id)
    assert (row.state, row.claim) == (DurableRunState.COMPLETED, 2)
    [step] = await second.store.steps(run_id)
    assert step.result == "second"
    assert not [r for r in first.records(run_id) if r.type == "workflow_needs_attention"]


async def test_only_one_of_two_ignis_continues_a_run(project: Project) -> None:
    project.script("one", "return await agent('look', {key: 'look', onInterrupted: 'rerun'})")
    project.work.answers["look"] = never
    igni = project.igni()
    run_id = await igni.start("one")
    await until(lambda: project.work.prompts)
    await igni.dies()
    project.work.answers["look"] = "seen"

    a, b = project.igni(), project.igni()
    run = await a.store.get(run_id)
    took = await asyncio.gather(a.runner.recover(run, a.chat()), b.runner.recover(run, b.chat()))
    await a.rests(run_id)
    await b.rests(run_id)

    assert sorted(took) == [False, True]
    assert len(project.work.prompts) == 2


# ── As before ─────────────────────────────────────────────────────


async def test_a_workflow_that_is_not_durable_keeps_nothing(project: Project) -> None:
    project.script(
        "plain",
        "await Promise.all([agent('a'), agent('b')])\nreturn typeof setInterval",
        meta="description: 'as ever'",
    )
    igni = project.igni()
    run_id = await igni.start("plain")
    run = await igni.rests(run_id)

    assert (run.state, run.result, run.durable) == ("completed", "function", False)
    assert await igni.store.get(run_id) is None
    assert not any(record.event_key for record in igni.records(run_id))
    with pytest.raises(ValueError, match="is not durable"):
        await igni.runner.resume(request=_resume(run_id), session=igni.chat())


async def test_a_durable_run_that_has_not_ended_outlives_fifty_later_ones(
    project: Project,
) -> None:
    project.script("one", "return await agent('look', {key: 'look'})")
    project.script("quick", "return 1", meta="description: 'quick'")
    project.work.answers["look"] = never
    igni = project.igni()
    run_id = await igni.start("one")
    await until(lambda: project.work.prompts)
    await igni.dies()
    igni = project.igni()
    await _continue(igni, run_id)
    old = igni.records(run_id)[0]
    for n in range(60):
        igni.chat().event_log.append(
            type(igni.chat().event_log[0])(
                seq=1000 + n,
                payload=old.model_copy(update={"workflow_run_id": f"wf_{n}", "payload": {}}),
            )
        )

    await igni.rests(await igni.start("quick"))

    assert igni.read(run_id).state == "needs_attention"
    with pytest.raises(LookupError):
        igni.read("wf_0")


async def test_the_runs_of_a_deleted_session_go_with_it(project: Project) -> None:
    project.script("one", "return await agent('a')")
    igni = project.igni()
    run_id = await igni.start("one")
    await igni.rests(run_id)

    igni.keeper._session_deleted("s-1")  # noqa: SLF001 — the pool's watcher
    await igni.keeper.look()

    assert await igni.store.get(run_id) is None
    assert await igni.store.steps(run_id) == []


async def test_a_session_without_a_store_refuses_a_durable_workflow(project: Project) -> None:
    project.script("one", "return 1")
    igni = project.igni()
    igni.runner._store = None  # noqa: SLF001 — a server built from parts has none

    started = await igni.runner.run(request=WorkflowRunRequest(name="one"), session=igni.chat())

    assert not started.ok
    assert "durable" in started.reason
