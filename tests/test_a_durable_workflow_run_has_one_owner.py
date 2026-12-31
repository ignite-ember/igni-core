"""An igni takes over a durable run only when the one that had it is gone."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from igni_core.backend import workflow_keeper
from igni_core.core.mcp.step_id import StepId
from igni_core.core.workflows.owner import SILENCE_SECONDS, AbandonedRuns, RunOwner
from igni_core.core.workflows.records import DurableRun, StepCall
from tests.durable_workflows import Project, never, until


class _Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def _run(owner: str, *, heartbeat: int = 0, claim: int = 1) -> DurableRun:
    run = DurableRun.new(
        workflow_run_id="wf_1", session_id="s", name="n", script="", args={}, started_at=1
    )
    return run.model_copy(update={"owner": owner, "heartbeat": heartbeat, "claim": claim})


def _watch(clock: _Clock, *, alive: bool = True, same_machine: bool = True) -> AbandonedRuns:
    return AbandonedRuns(same_machine=same_machine, clock=clock, alive=lambda pid: alive)


def test_a_run_this_igni_works_on_is_not_abandoned() -> None:
    assert not _watch(_Clock()).is_abandoned(_run(RunOwner.ID), live_here=True)


@pytest.mark.parametrize("owner", ["", RunOwner.ID], ids=["let go", "dropped here"])
def test_a_run_let_go_or_dropped_here_is_abandoned(owner: str) -> None:
    assert _watch(_Clock()).is_abandoned(_run(owner), live_here=False)


def test_a_run_of_a_process_that_is_gone_is_abandoned_at_once_on_its_own_machine() -> None:
    assert _watch(_Clock(), alive=False).is_abandoned(_run("99:abc"), live_here=False)


def test_another_machines_process_id_says_nothing_about_a_shared_database() -> None:
    watch = _watch(_Clock(), alive=False, same_machine=False)
    assert not watch.is_abandoned(_run("99:abc"), live_here=False)


def test_a_silent_owner_is_given_its_time_from_when_this_igni_first_looked() -> None:
    clock = _Clock()
    watch = _watch(clock, same_machine=False)
    assert not watch.is_abandoned(_run("99:abc", heartbeat=3), live_here=False)
    clock.now += SILENCE_SECONDS - 1
    assert not watch.is_abandoned(_run("99:abc", heartbeat=4), live_here=False), "it moved"
    clock.now += SILENCE_SECONDS - 1
    assert not watch.is_abandoned(_run("99:abc", heartbeat=4), live_here=False)
    clock.now += 1
    assert watch.is_abandoned(_run("99:abc", heartbeat=4), live_here=False)


def test_an_owner_moves_its_heartbeat_well_within_the_silence_it_is_given() -> None:
    assert workflow_keeper.WorkflowKeeper.INTERVAL_SECONDS * 3 < SILENCE_SECONDS


def test_an_owner_is_named_by_its_process() -> None:
    assert RunOwner.pid_of(RunOwner.ID) == os.getpid()
    assert RunOwner.pid_of("nobody") is None


def test_each_try_of_a_step_knows_the_ones_before_it() -> None:
    assert StepCall(name="a#b", call_id="a#b").earlier() == []
    assert StepCall(name="draft", call_id="draft#3").earlier() == ["draft", "draft#2"]


@pytest.mark.needs_node
async def test_a_live_runs_heartbeat_moves_and_its_step_is_named_to_the_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from igni_core.core.db.urls import DatabaseUrl

    project = Project(DatabaseUrl.for_file(tmp_path / "w.db"), tmp_path / "project")
    project.script(
        "one",
        "await tool('mcp_records_file', {}, {key: 'file'})\nreturn await agent('look', {key: 'l'})",
    )
    project.work.answers["look"] = never
    seen: list[dict[str, str]] = []
    file = project.work.file

    async def told(**kwargs: object) -> str:
        seen.append(StepId.meta())
        return await file(**kwargs)

    monkeypatch.setattr(project.work, "file", told)
    igni = project.igni()
    run_id = await igni.start("one")
    await until(lambda: project.work.prompts)

    igni.keeper.INTERVAL_SECONDS = 0.02  # type: ignore[misc]
    igni.keeper.start()
    igni.keeper.start()
    for _ in range(200):
        if (row := await igni.store.get(run_id)) and row.heartbeat > 1:
            break
        await asyncio.sleep(0.02)
    await igni.keeper.stop()

    assert row is not None and row.heartbeat > 1 and row.claim == 1
    assert seen == [{"igni/step": f"{run_id}:file"}]
    assert StepId.meta() == {}
    await igni.dies()
