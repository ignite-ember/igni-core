"""A scheduled task runs in a session of its own, which the person can watch and answer.

The owner's decisions (2026-11-29), each pinned here against the backend the
app builds — the orchestrator, the pool's real session factory, real
:class:`BackendServer` sessions with their agent, tools, approvals and
database; only the language model is a script:

* every run opens its own session, titled ``<task> · <day> <month> <time>``,
  tagged with the task and its fire time, streamed to every window like a
  turn and kept; the person's open chat is never touched or blocked;
* a run that needs an approval pauses there and waits for the person; one
  nobody answers gives up after the wait, saying why in its session;
* a task keeps the sessions of its last runs only, and a line for every run;
* the run's mode is the task's — Ask pauses, Auto runs what would ask,
  Strict refuses it — held at fire time to the organisation's policy;
* the scheduler's pushes carry the run's session.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from igni_core.core.activity import ActivityRegistry
from igni_core.core.config.models import ModelRegistry
from igni_core.core.config.permission_eval.mode_policy import ModePolicy
from igni_core.core.scheduler.models import ScheduledTask, TaskStatus
from igni_core.core.scheduler.prompt import wrap_scheduled_prompt
from igni_core.core.scheduler.run_mode import TaskRunMode
from igni_core.core.scheduler.run_outcome import RunOutcome
from igni_core.core.scheduler.run_record import ScheduledRun
from igni_core.core.session.event_log_schema import VisualizationDeltaPayload
from igni_core.protocol import messages as msg
from igni_core.protocol.schemas.enums import PushChannel
from tests.scheduled_run_rig import (
    REPORT,
    Brain,
    Rig,
    ScriptedModel,
    calm_safety_model,
    eventually,
)


@pytest.fixture
def brain(monkeypatch) -> Brain:
    brain = Brain()
    monkeypatch.setattr(ModelRegistry, "get_model", lambda self, name=None: ScriptedModel(brain))
    monkeypatch.setattr(ModelRegistry, "get_context_window", lambda self, name=None: 200_000)
    calm_safety_model(monkeypatch)
    return brain


@pytest.fixture
async def rig(tmp_path: Path, brain: Brain):
    rig = await Rig(tmp_path).start()
    try:
        yield rig
    finally:
        await rig.stop()


# ── A chat per run ───────────────────────────────────────────────


async def test_a_run_opens_its_own_session_titled_and_tagged_with_its_task(rig: Rig) -> None:
    task = await rig.schedule("Check the nightly build\nand report")

    run = await rig.run_of(task)

    assert run.session_id and run.session_id != rig.backend.session_id
    wall = task.zone.to_wall(run.fired_at)
    assert run.title == f"Check the nightly build · {wall.day} {wall:%b %H:%M}"
    listed = {s.session_id: s for s in (await rig.backend.list_sessions()).sessions}
    entry = listed[run.session_id]
    assert entry.name == run.title
    assert entry.scheduled_task_id == task.series_id
    assert entry.scheduled_fired_at == run.fired_at.isoformat()
    await rig.status_of(task, TaskStatus.completed)


async def test_a_run_never_touches_or_blocks_the_open_chat(rig: Rig, brain: Brain) -> None:
    await asyncio.wait_for(rig.send(msg.UserMessage(id="m-1", text="hi there")), 20)
    before = await rig.stored_runs(rig.backend, rig.backend.session_id)

    brain.hold()
    task = await rig.schedule("Summarise the logs slowly")
    await asyncio.wait_for(brain.holding.wait(), 20)
    # The run is working; the person's chat answers meanwhile.
    await asyncio.wait_for(rig.send(msg.UserMessage(id="m-2", text="still there?")), 20)
    brain.release.set()
    run = await rig.run_of(task)

    after = await rig.stored_runs(rig.backend, rig.backend.session_id)
    assert len(after) == len(before) + 1, "only the person's own message went in"
    asked = [m.content for r in after for m in r.messages or [] if m.role == "user"]
    assert all("<scheduled-run>" not in str(a) for a in asked), "no scheduled prompt in the chat"
    assert rig.backend.session_id != run.session_id
    assert not [
        m
        for m in rig.sent_in(rig.backend.session_id)
        if isinstance(m, msg.UserMessageReceived) and "Summarise" in m.text
    ]


async def test_the_run_is_streamed_to_the_windows_and_kept_in_its_session(rig: Rig) -> None:
    task = await rig.schedule("Check the nightly build")

    run = await rig.run_of(task)

    sent = rig.sent_in(run.session_id)
    echo = [m for m in sent if isinstance(m, msg.UserMessageReceived)]
    assert [e.text for e in echo] == ["Check the nightly build"], "the description, unwrapped"
    assert any(isinstance(m, msg.RunStarted) for m in sent), "streamed live"
    assert any(isinstance(m, msg.RunCompleted) for m in sent)
    stored = await rig.stored_runs(rig.runtime(run.session_id).backend, run.session_id)
    assert len(stored) == 1
    # The task's prompt, wrapped as it always was, as the session's turn: the
    # turn path puts its usual datetime line before it.
    prompt = stored[0].input.input_content
    assert prompt.endswith("\n" + wrap_scheduled_prompt("Check the nightly build"))
    assert prompt.startswith("<system-context>Current datetime: ")
    assert stored[0].content == REPORT
    assert run.detail == REPORT
    assert run.input_tokens > 0 and run.output_tokens > 0
    assert run.duration_seconds > 0
    assert run.ended_at is not None


async def test_the_pushes_carry_the_run_s_session(rig: Rig) -> None:
    task = await rig.schedule("Check the nightly build")

    run = await rig.run_of(task)

    started = await eventually(lambda: _async(rig.pushes(PushChannel.SCHEDULER_STARTED)))
    completed = await eventually(lambda: _async(rig.pushes(PushChannel.SCHEDULER_COMPLETED)))
    assert started == [
        {
            "task_id": task.id,
            "description": "Check the nightly build",
            "session_id": run.session_id,
            "run_id": run.run_id,
            "fired_at": run.fired_at.isoformat(),
        }
    ]
    assert completed == [
        {
            "task_id": task.id,
            "description": "Check the nightly build",
            "result": REPORT,
            "session_id": run.session_id,
            "run_id": run.run_id,
            "outcome": "succeeded",
        }
    ]


async def _async(value: Any) -> Any:
    return value


# ── Approvals pause and ask ──────────────────────────────────────


async def test_an_approval_pauses_the_run_and_answering_it_finishes_the_run(rig: Rig) -> None:
    task = await rig.schedule("deploy the site", recurrence="every 1 days")

    waiting = await rig.run_of(task, RunOutcome.WAITING)
    (requirement_id,) = rig.waiting(waiting.session_id)
    assert waiting.give_up_at is not None
    assert not (rig.project / "deployed.txt").exists()
    assert (await rig.tasks.get(task.id)).status is TaskStatus.running  # type: ignore[union-attr]
    nxt = await eventually(lambda: _the_other_tasks(rig, task))
    assert [t.series_id for t in nxt] == [task.series_id], "the schedule did not wait"
    listed = {s.session_id: s for s in (await rig.backend.list_sessions()).sessions}
    assert listed[waiting.session_id].has_paused_run

    answer = msg.HITLResponse(
        id="h-1", requirement_id=requirement_id, action="confirm", session_id=waiting.session_id
    )
    await asyncio.wait_for(rig.send(answer), 20)

    done = await rig.run_of(task)
    assert (rig.project / "deployed.txt").exists()
    assert done.detail == "Deployed."
    assert done.session_id == waiting.session_id
    await rig.status_of(task, TaskStatus.completed)


async def test_a_run_nobody_answers_gives_up_and_says_why_in_its_session(rig: Rig) -> None:
    rig.settings.scheduler.approval_wait_hours = 0.3 / 3600
    task = await rig.schedule("deploy the site")

    gave_up = await rig.run_of(task, RunOutcome.GAVE_UP)

    assert gave_up.detail == (
        "Nobody answered this run's approval within 1 minute, so it gave up. "
        "The call it was waiting on was not run."
    )
    assert not (rig.project / "deployed.txt").exists()
    assert rig.waiting(gave_up.session_id) == [], "its approval went with it"
    backend = rig.runtime(gave_up.session_id).backend
    notices = [
        e.payload
        for e in backend.session_events("visualization_delta")
        if isinstance(e.payload, VisualizationDeltaPayload)
    ]
    assert [n.title for n in notices] == ["This run gave up"]
    assert "Nobody answered" in notices[0].spec_json
    failed = await rig.status_of(task, TaskStatus.failed)
    assert failed.error == gave_up.detail


async def test_a_suspended_vm_is_woken_when_a_waiting_run_is_due_to_give_up(rig: Rig) -> None:
    task = await rig.schedule("deploy the site")

    waiting = await rig.run_of(task, RunOutcome.WAITING)

    assert ActivityRegistry.shared().wake_at() == waiting.give_up_at
    assert rig.runtime(waiting.session_id).is_busy(), "held: the evictor spares it"
    (requirement_id,) = rig.waiting(waiting.session_id)
    answer = msg.HITLResponse(
        id="h-1", requirement_id=requirement_id, action="confirm", session_id=waiting.session_id
    )
    await asyncio.wait_for(rig.send(answer), 20)
    await rig.run_of(task)
    assert ActivityRegistry.shared().wake_at() is None, "nothing left to wake for"
    assert not rig.runtime(waiting.session_id).is_busy(), "let go once the run is over"


async def test_a_second_approval_waits_its_own_full_wait(tmp_path: Path, brain: Brain) -> None:
    """Looked at once a second, the run never sees the resumed turn working between the two."""
    rig = await Rig(tmp_path, look_every=1.0).start()
    try:
        await _second_approval(rig)
    finally:
        await rig.stop()


async def _second_approval(rig: Rig) -> None:
    task = await rig.schedule("deploy the site twice")
    first = await rig.run_of(task, RunOutcome.WAITING)
    (one,) = rig.waiting(first.session_id)
    answer = msg.HITLResponse(
        id="h-1", requirement_id=one, action="confirm", session_id=first.session_id
    )
    await asyncio.wait_for(rig.send(answer), 20)

    async def paused_again() -> ScheduledRun | None:
        (run,) = await rig.log.for_task(task.series_id)
        waiting = run.outcome is RunOutcome.WAITING and run.give_up_at != first.give_up_at
        return run if waiting and rig.waiting(run.session_id) else None

    second = await eventually(paused_again)
    assert second.give_up_at is not None and first.give_up_at is not None
    assert second.give_up_at > first.give_up_at, "the wait starts again"
    assert ActivityRegistry.shared().wake_at() == second.give_up_at
    assert (rig.project / "deployed.txt").exists()


# ── Retention ────────────────────────────────────────────────────


async def test_a_task_keeps_its_last_runs_sessions_and_a_line_for_every_run(rig: Rig) -> None:
    rig.settings.scheduler.keep_runs = 2
    assert rig.orchestrator is not None
    deleted: list[str] = []
    rig.orchestrator.pool.watch_deletions(deleted.append)
    first = await rig.schedule("Check the nightly build")
    await rig.run_of(first)
    occurrences = [first]
    for _ in range(3):
        nxt = await rig.schedule("Check the nightly build", series_id=first.series_id)
        await rig.run_of(nxt)
        occurrences.append(nxt)

    async def pruned() -> list[ScheduledRun] | None:
        runs = await rig.log.for_task(first.series_id)
        return runs if sum(r.session_deleted for r in runs) == 2 else None

    runs = await eventually(pruned)
    assert len(runs) == 4, "a line for every run"
    assert [r.session_deleted for r in runs] == [False, False, True, True], "newest first"
    listed = {s.session_id for s in (await rig.backend.list_sessions()).sessions}
    assert {r.session_id for r in runs[:2]} <= listed
    assert not {r.session_id for r in runs[2:]} & listed
    assert all(r.outcome is RunOutcome.SUCCEEDED for r in runs)
    # Whoever keeps something of a session (its terminals) is told it went.
    assert sorted(deleted) == sorted(r.session_id for r in runs[2:])


# ── The run mode ─────────────────────────────────────────────────


async def test_auto_runs_a_call_that_would_ask(rig: Rig) -> None:
    task = await rig.schedule("deploy the site", mode=TaskRunMode.AUTO)

    run = await rig.run_of(task)

    assert (rig.project / "deployed.txt").exists()
    assert (run.effective_mode, run.clamped) == ("bypassPermissions", False)
    assert run.detail == "Deployed."


async def test_strict_refuses_a_call_that_would_ask(rig: Rig) -> None:
    task = await rig.schedule("deploy the site", mode=TaskRunMode.STRICT)

    run = await rig.run_of(task)

    assert not (rig.project / "deployed.txt").exists()
    assert (run.effective_mode, run.detail) == ("dontAsk", "Not run.")
    assert rig.waiting(run.session_id) == [], "nothing was asked"


async def test_ask_pauses_on_the_call(rig: Rig) -> None:
    task = await rig.schedule("deploy the site", mode=TaskRunMode.ASK)

    run = await rig.run_of(task, RunOutcome.WAITING)

    assert run.effective_mode == "default"
    assert len(rig.waiting(run.session_id)) == 1


async def test_the_policy_at_fire_time_holds_auto_back(rig: Rig) -> None:
    rig.policy = ModePolicy(allow_bypass=False, bypass_source="group policy")
    task = await rig.schedule("deploy the site", mode=TaskRunMode.AUTO)

    run = await rig.run_of(task, RunOutcome.WAITING)

    assert (run.mode, run.effective_mode, run.clamped) == (TaskRunMode.AUTO, "default", True)
    assert "does not allow Auto" in run.detail and "ran as Ask" in run.detail
    assert not (rig.project / "deployed.txt").exists(), "it asks instead"
    stored = await rig.tasks.get(task.id)
    assert stored is not None and stored.permission_mode is TaskRunMode.AUTO, "the task keeps it"


async def _the_other_tasks(rig: Rig, task: ScheduledTask) -> list[ScheduledTask]:
    """The tasks besides this one: the next occurrence, once the scheduler has made it.

    The run's pause is written down before the next occurrence is made,
    so the two are not there at the same moment.
    """
    return [t for t in await rig.tasks.get_all() if t.id != task.id]


async def test_a_run_mode_set_after_the_fact_is_the_next_run_s(rig: Rig) -> None:
    task = await rig.schedule("deploy the site", recurrence="every 1 days")
    waiting = await rig.run_of(task, RunOutcome.WAITING)
    (nxt,) = await eventually(lambda: _the_other_tasks(rig, task))

    answered = await rig.backend.controllers.loop.scheduler.set_mode(task.id, TaskRunMode.STRICT)

    assert answered.permission_mode is TaskRunMode.STRICT
    (still,) = await rig.log.for_task(task.series_id)
    assert still.effective_mode == "default", "the run already going keeps the mode it began in"
    assert (await rig.tasks.get(nxt.id)).permission_mode is TaskRunMode.STRICT  # type: ignore[union-attr]
    runs = await rig.backend.controllers.loop.scheduler.runs_of(nxt.id)
    assert [r.run_id for r in runs] == [waiting.run_id], "listed under the series"


# ── After a restart ──────────────────────────────────────────────


async def test_a_run_waiting_when_igni_stopped_is_answered_after_it_starts_again(
    tmp_path: Path, brain: Brain
) -> None:
    first = await Rig(tmp_path).start()
    task = await first.schedule("deploy the site")
    waiting = await first.run_of(task, RunOutcome.WAITING)
    await first.stop()
    ActivityRegistry.reset_shared()  # a new process knows of no wake

    again = await Rig(tmp_path).start()
    try:
        (requirement_id,) = await eventually(lambda: _async(_loaded_waiting(again, waiting)))
        assert ActivityRegistry.shared().wake_at() == waiting.give_up_at, "the give-up still wakes"
        answer = msg.HITLResponse(
            id="h-1", requirement_id=requirement_id, action="confirm", session_id=waiting.session_id
        )
        await asyncio.wait_for(again.send(answer), 20)
        done = await again.run_of(task)
        assert done.run_id == waiting.run_id and done.detail == "Deployed."
        assert (again.project / "deployed.txt").exists()
        await again.status_of(task, TaskStatus.completed)
    finally:
        await again.stop()


def _loaded_waiting(rig: Rig, run: ScheduledRun) -> list[str]:
    assert rig.orchestrator is not None
    if rig.orchestrator.pool.find(run.session_id) is None:
        return []
    return rig.waiting(run.session_id)


async def test_a_run_working_when_igni_stopped_is_recorded_failed(
    tmp_path: Path, brain: Brain
) -> None:
    rig = Rig(tmp_path)
    task = await rig.schedule("Check the nightly build")
    await rig.tasks.update_status(task.id, TaskStatus.running)
    left = ScheduledRun.fire(
        task_id=task.series_id,
        occurrence_id=task.id,
        session_id="gone1234",
        title="Check the nightly build",
        mode=task.permission_mode,
    )
    await rig.log.save(left)
    await rig.start()
    try:
        dead = await rig.run_of(task, RunOutcome.FAILED)
        assert dead.detail == "igni stopped before the run finished."
        failed = await rig.status_of(task, TaskStatus.failed)
        assert failed.error == dead.detail
    finally:
        await rig.stop()
