"""A scheduled task can repeat by cron, start a workflow, try a failed run again, and be made by a program.

The parts that need no backend are checked on their own; the workflow and
the retries run against the backend the app builds (``scheduled_run_rig``),
with real sessions of the pool and a real workflow process.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from igni_core.backend import workflow_run
from igni_core.backend.schemas_workflow_waits import WorkflowAnswerRequest
from igni_core.backend.server_scheduler import SchedulerController
from igni_core.core.activity import ActivityRegistry
from igni_core.core.config.models import ModelRegistry
from igni_core.core.scheduler.cron import CronSchedule
from igni_core.core.scheduler.db_models import ScheduledTaskModel
from igni_core.core.scheduler.models import ScheduledTask, TaskStatus
from igni_core.core.scheduler.run_mode import TaskRunMode
from igni_core.core.scheduler.run_outcome import RunOutcome
from igni_core.core.scheduler.run_record import ScheduledRun
from igni_core.core.scheduler.runner import SchedulerRunner
from igni_core.core.scheduler.store import TaskStore
from igni_core.core.scheduler.task_spec import ScheduledTaskSpec
from igni_core.core.scheduler.task_zone import TaskTimeZone
from tests.scheduled_run_rig import Brain, Rig, ScriptedModel, calm_safety_model, eventually

AMSTERDAM = TaskTimeZone.named("Europe/Amsterdam")


# ── Cron ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("expression", "after", "expected"),
    [
        ("0 9 * * 1-5", datetime(2026, 12, 25, 10, 0), datetime(2026, 12, 28, 9, 0)),  # Fri → Mon
        ("*/15 * * * *", datetime(2026, 12, 22, 10, 7), datetime(2026, 12, 22, 10, 15)),
        ("30 2 1 * *", datetime(2026, 12, 22, 0, 0), datetime(2027, 1, 1, 2, 30)),
        ("0 0 29 feb *", datetime(2026, 3, 1, 0, 0), datetime(2028, 2, 29, 0, 0)),
        ("0 12 * jan-mar sun", datetime(2026, 12, 22, 0, 0), datetime(2027, 1, 3, 12, 0)),
        ("0 8 1 * mon", datetime(2026, 12, 1, 9, 0), datetime(2026, 12, 7, 8, 0)),  # day OR weekday
        ("0 8 * * 7", datetime(2026, 12, 22, 0, 0), datetime(2026, 12, 27, 8, 0)),  # 7 is Sunday
        ("5,10 3 * * *", datetime(2026, 12, 22, 3, 5), datetime(2026, 12, 22, 3, 10)),
    ],
)
def test_a_cron_expression_fires_when_cron_would(
    expression: str, after: datetime, expected: datetime
) -> None:
    schedule = CronSchedule.parse(expression)
    assert schedule is not None
    assert schedule.next_wall_after(after) == expected


@pytest.mark.parametrize(
    "expression",
    [
        "",
        "* * * *",
        "60 * * * *",
        "* 24 * * *",
        "0 0 0 * *",
        "0 0 * 13 *",
        "*/0 * * * *",
        "a b c d e",
    ],
)
def test_an_expression_that_is_not_cron_is_refused(expression: str) -> None:
    assert CronSchedule.parse(expression) is None


def test_a_date_that_never_comes_never_fires() -> None:
    schedule = CronSchedule.parse("0 0 31 feb *")
    assert schedule is not None
    assert schedule.next_wall_after(datetime(2026, 1, 1)) is None


def test_a_cron_task_keeps_its_wall_clock_across_daylight_saving() -> None:
    first = datetime(2027, 3, 26, 9, 0)  # a Friday, before the clocks go forward
    task = ScheduledTask.new(
        "Report", first, recurrence="cron 0 9 * * 1-5", time_zone="Europe/Amsterdam"
    )

    after = task.next_occurrence(task.due + timedelta(minutes=5))

    assert after is not None
    assert after.scheduled_at == datetime(2027, 3, 29, 9, 0)
    assert after.due == datetime(2027, 3, 29, 7, 0, tzinfo=UTC)  # CEST is UTC+2
    assert after.recurrence == "cron 0 9 * * 1-5"


def test_a_task_takes_only_the_canonical_cron_form() -> None:
    ScheduledTask.new("x", datetime(2027, 1, 1), recurrence="cron 0 9 * * 1-5")
    for bad in ("cron 0 9 * *", "cron  0 9 * * 1-5", "0 9 * * 1-5"):
        with pytest.raises(ValueError, match="canonical"):
            ScheduledTask.new("x", datetime(2027, 1, 1), recurrence=bad)


def test_a_stored_cron_task_is_read_back_with_its_workflow_and_retries() -> None:
    task = ScheduledTask.new(
        "Nightly",
        datetime(2027, 1, 1, 9),
        recurrence="cron 0 9 * * *",
        workflow="nightly",
        workflow_args={"depth": 2, "tags": ["a"]},
        retries=3,
    )

    read = ScheduledTaskModel.from_task(task).to_task()

    assert read is not None
    assert (read.recurrence, read.workflow, read.workflow_args, read.retries) == (
        "cron 0 9 * * *",
        "nightly",
        {"depth": 2, "tags": ["a"]},
        3,
    )


# ── A task asked for by a program ────────────────────────────────


def test_a_spec_reads_a_repeat_a_once_and_a_cron_in_its_zone() -> None:
    repeat = ScheduledTaskSpec(description="d", when="every 2 hours").to_task(AMSTERDAM)
    once = ScheduledTaskSpec(description="d", when="2031-03-20 14:00").to_task(AMSTERDAM)
    cron = ScheduledTaskSpec(
        description="d", cron="0 9 * * 1-5", time_zone="America/New_York"
    ).to_task(AMSTERDAM)

    assert repeat.recurrence == "every 2 hours" and repeat.time_zone == "Europe/Amsterdam"
    assert once.recurrence == "" and once.scheduled_at == datetime(2031, 3, 20, 14, 0)
    assert cron.recurrence == "cron 0 9 * * 1-5" and cron.time_zone == "America/New_York"
    assert cron.scheduled_at.hour == 9 and cron.scheduled_at.minute == 0


@pytest.mark.parametrize(
    ("fields", "why"),
    [
        ({"when": "daily", "cron": "0 9 * * *"}, "either"),
        ({}, "say when"),
        ({"cron": "0 9 * *"}, "five-field"),
        ({"when": "whenever you like"}, "could not read"),
        ({"when": "daily", "permission_mode": TaskRunMode.AUTO}, "only the person"),
    ],
)
def test_a_spec_that_cannot_be_scheduled_says_why(fields: dict[str, Any], why: str) -> None:
    with pytest.raises(ValueError, match=why):
        ScheduledTaskSpec(description="d", **fields).to_task(AMSTERDAM)


def test_a_spec_takes_at_most_five_retries() -> None:
    with pytest.raises(ValueError):
        ScheduledTaskSpec(description="d", when="daily", retries=6)


def _controller(tmp_path: Path) -> SchedulerController:
    session = SimpleNamespace(project_dir=str(tmp_path))
    return SchedulerController(session, None, gate=SimpleNamespace(reason=""))  # type: ignore[arg-type]


async def test_a_program_makes_changes_and_deletes_a_task(tmp_path: Path) -> None:
    controller = _controller(tmp_path)
    store = TaskStore(project_dir=tmp_path)

    made = await controller.create(
        ScheduledTaskSpec(description="Nightly", cron="0 2 * * *", workflow="nightly", retries=2)
    )
    assert (await store.get(made.id)) == made

    changed = await controller.update(
        made.id,
        ScheduledTaskSpec(description="Hourly report", when="every 1 hours"),
        TaskRunMode.STRICT,
    )
    stored = await store.get(made.id)
    assert stored == changed
    assert (stored.series_id, stored.description, stored.recurrence, stored.workflow) == (
        made.series_id,
        "Hourly report",
        "every 1 hours",
        "",
    )
    assert stored.permission_mode is TaskRunMode.STRICT

    assert await controller.delete(made.id) == 1
    assert await store.get(made.id) is None


async def test_an_update_keeps_the_mode_unless_given_and_never_gives_auto(tmp_path: Path) -> None:
    controller = _controller(tmp_path)
    store = TaskStore(project_dir=tmp_path)
    made = await controller.create(ScheduledTaskSpec(description="d", when="daily"))
    await store.set_mode(made.id, TaskRunMode.AUTO)  # the person, in igni's window

    kept = await controller.update(made.id, ScheduledTaskSpec(description="e", when="daily"), None)

    assert kept.permission_mode is TaskRunMode.AUTO
    with pytest.raises(ValueError, match="only the person"):
        await controller.update(
            made.id, ScheduledTaskSpec(description="e", when="daily"), TaskRunMode.AUTO
        )


async def test_only_a_pending_task_is_changed(tmp_path: Path) -> None:
    controller = _controller(tmp_path)
    store = TaskStore(project_dir=tmp_path)
    made = await controller.create(ScheduledTaskSpec(description="d", when="daily"))
    await store.update_status(made.id, TaskStatus.running)

    with pytest.raises(ValueError, match="only a pending task"):
        await controller.update(made.id, ScheduledTaskSpec(description="e", when="daily"), None)
    with pytest.raises(ValueError, match="no scheduled task"):
        await controller.update("nope", ScheduledTaskSpec(description="e", when="daily"), None)


async def test_deleting_a_series_keeps_its_running_occurrence_cancelled(tmp_path: Path) -> None:
    store = TaskStore(project_dir=tmp_path)
    first = ScheduledTask.new("d", datetime(2027, 1, 1), recurrence="every 1 days", retries=1)
    nxt = first.next_occurrence(first.due)
    retry = first.retry("run-1", datetime.now(UTC))
    for task in (first, nxt, retry):
        assert task is not None
        await store.add(task)
    await store.update_status(first.id, TaskStatus.running)

    assert await _controller(tmp_path).delete(nxt.id) == 2  # type: ignore[union-attr]

    left = await store.get_all(include_done=True)
    assert [(t.id, t.status) for t in left] == [(first.id, TaskStatus.cancelled)]
    with pytest.raises(ValueError, match="no scheduled task"):
        await _controller(tmp_path).delete("nope")


# ── Retries ──────────────────────────────────────────────────────


class _Handle:
    def __init__(self, task: ScheduledTask, outcome: RunOutcome) -> None:
        self._run = ScheduledRun.fire(
            task_id=task.series_id,
            occurrence_id=task.id,
            session_id="s",
            title="",
            mode=task.permission_mode,
            attempt=task.attempt,
            retry_of=task.retry_of,
        )
        self._outcome = outcome

    @property
    def run(self) -> ScheduledRun:
        return self._run

    async def first_stop(self) -> ScheduledRun:
        self._run = self._run.ended(self._outcome, "it broke")
        return self._run

    async def settled(self) -> ScheduledRun:
        return self._run

    async def abort(self, reason: str) -> ScheduledRun:
        return self._run


class _Launcher:
    def __init__(self, outcome: RunOutcome) -> None:
        self.outcome = outcome
        self.runs: list[ScheduledRun] = []

    async def launch(self, task: ScheduledTask) -> _Handle:
        handle = _Handle(task, self.outcome)
        self.runs.append(handle.run)
        return handle

    async def adopt_unsettled(self) -> list[Any]:
        return []


async def _run_once(
    store: TaskStore, task: ScheduledTask, outcome: RunOutcome
) -> list[ScheduledTask]:
    """Run ``task`` once with ``outcome``; the tasks it left behind besides itself."""
    runner = SchedulerRunner(store, launcher=_Launcher(outcome))  # type: ignore[arg-type]
    await store.add(task)
    await runner._execute_task(task)
    return [t for t in await store.get_all(include_done=True) if t.id != task.id]


async def test_a_failed_run_is_tried_again_a_minute_later(tmp_path: Path) -> None:
    store = TaskStore(project_dir=tmp_path)
    task = ScheduledTask.new("d", datetime.now() - timedelta(seconds=1), retries=2)

    (retry,) = await _run_once(store, task, RunOutcome.FAILED)

    assert (retry.attempt, retry.series_id, retry.recurrence) == (1, task.series_id, "")
    assert retry.retry_of.startswith("run-")
    left = retry.due - datetime.now(UTC)
    assert timedelta(seconds=50) < left <= timedelta(minutes=1)


async def test_the_last_try_is_not_tried_again(tmp_path: Path) -> None:
    store = TaskStore(project_dir=tmp_path)
    task = ScheduledTask.new("d", datetime.now(), retries=2, attempt=2, retry_of="run-x")

    assert await _run_once(store, task, RunOutcome.FAILED) == []


@pytest.mark.parametrize("outcome", [RunOutcome.SUCCEEDED, RunOutcome.GAVE_UP])
async def test_a_run_that_succeeded_or_gave_up_is_not_tried_again(
    tmp_path: Path, outcome: RunOutcome
) -> None:
    store = TaskStore(project_dir=tmp_path)
    task = ScheduledTask.new("d", datetime.now(), retries=3)

    assert await _run_once(store, task, outcome) == []


async def test_a_recurring_task_that_fails_gets_both_its_retry_and_its_next_time(
    tmp_path: Path,
) -> None:
    store = TaskStore(project_dir=tmp_path)
    task = ScheduledTask.new("d", datetime.now(), recurrence="every 1 days", retries=1)

    others = await _run_once(store, task, RunOutcome.FAILED)

    assert sorted((t.attempt, t.recurrence) for t in others) == [(0, "every 1 days"), (1, "")]


async def test_a_cancelled_task_is_not_tried_again(tmp_path: Path) -> None:
    store = TaskStore(project_dir=tmp_path)
    task = ScheduledTask.new("d", datetime.now(), retries=3)
    runner = SchedulerRunner(store, launcher=_Launcher(RunOutcome.FAILED))  # type: ignore[arg-type]
    await store.add(task)
    await store.cancel(task.id)

    await runner._execute_task(task)

    assert [t.id for t in await store.get_all(include_done=True)] == [task.id]


# ── A workflow, run by the scheduler in a session of its own ────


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
    workflows = rig.project / ".igni" / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "tally.mjs").write_text(
        'export const meta = { name: "tally", description: "Adds up" }\n'
        "log(`adding ${args.items.length}`)\n"
        "return { total: args.items.reduce((a, b) => a + b, 0) }\n"
    )
    (workflows / "broken.mjs").write_text(
        'export const meta = { name: "broken", description: "Fails" }\n'
        'throw new Error("the source was down")\n'
    )
    await rig.start()
    try:
        yield rig
    finally:
        await rig.stop()


async def _scheduled(rig: Rig, workflow: str, **kw: Any) -> ScheduledTask:
    task = ScheduledTask.new(
        f"Run {workflow}", datetime.now() - timedelta(seconds=1), workflow=workflow, **kw
    )
    await rig.tasks.add(task)
    return task


async def test_a_task_starts_its_workflow_and_its_run_ends_as_the_workflow_did(rig: Rig) -> None:
    task = await _scheduled(rig, "tally", workflow_args={"items": [1, 2, 3]})

    run = await rig.run_of(task)

    assert run.workflow_run_id
    assert run.detail == '{"total": 6}'
    detail = rig.runtime(run.session_id).workflows.read_run(  # type: ignore[union-attr]
        session=rig.runtime(run.session_id).backend.session, workflow_run_id=run.workflow_run_id
    )
    assert detail.args == {"items": [1, 2, 3]} and detail.state == "completed"
    await rig.status_of(task, TaskStatus.completed)


def _asks(rig: Rig) -> None:
    (rig.project / ".igni" / "workflows" / "asks.mjs").write_text(
        'export const meta = { name: "asks", description: "Asks", durable: true }\n'
        "const said = await ask({ key: 'ok', title: 'Go on?', onExpire: 'fail' })\n"
        "return { option: said.option }\n"
    )


async def _answer(rig: Rig, run: ScheduledRun) -> None:
    runtime = rig.runtime(run.session_id)
    assert runtime.workflows is not None
    await runtime.workflows.answer(
        request=WorkflowAnswerRequest(
            workflow_run_id=run.workflow_run_id, key="ok", option="approve"
        ),
        session=runtime.backend.session,
        by="ana",
    )


async def test_a_run_whose_workflow_waits_is_waiting_and_ends_with_its_answer(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(workflow_run, "PARK_AFTER_SECONDS", 0.1)
    _asks(rig)
    task = await _scheduled(rig, "asks")

    waiting = await rig.run_of(task, RunOutcome.WAITING)
    assert waiting.give_up_at is None, "the question has its own time to expire"
    assert not rig.runtime(waiting.session_id).workflows.has_live_runs()  # type: ignore[union-attr]

    await _answer(rig, waiting)
    done = await rig.run_of(task)
    assert (done.run_id, done.detail) == (waiting.run_id, '{"option": "approve"}')
    await rig.status_of(task, TaskStatus.completed)


@pytest.mark.parametrize("park_after", [0.1, 30])
async def test_a_run_whose_workflow_waits_goes_on_after_igni_starts_again(
    tmp_path: Path, brain: Brain, monkeypatch: pytest.MonkeyPatch, park_after: float
) -> None:
    """With the longer wait igni stops while the run still counts as working."""
    monkeypatch.setattr(workflow_run, "PARK_AFTER_SECONDS", park_after)
    first = Rig(tmp_path)
    (first.project / ".igni" / "workflows").mkdir(parents=True)
    _asks(first)
    await first.start()
    task = await _scheduled(first, "asks", recurrence="every 1 days")
    wanted = RunOutcome.WAITING if park_after < 1 else RunOutcome.RUNNING
    left = await first.run_of(task, wanted)
    if wanted is RunOutcome.RUNNING:

        async def named() -> ScheduledRun | None:
            run = await first.run_of(task, wanted)
            return run if run.workflow_run_id else None

        left = await eventually(named)
        runtime = first.runtime(left.session_id)
        assert runtime.workflows is not None

        async def asked() -> Any:
            return await runtime.workflows.waits(session=runtime.backend.session)

        await eventually(asked)
    await first.stop()
    ActivityRegistry.reset_shared()

    again = await Rig(tmp_path).start()
    try:

        async def loaded() -> bool:
            assert again.orchestrator is not None
            return again.orchestrator.pool.find(left.session_id) is not None

        await eventually(loaded)
        waiting = await again.run_of(task, RunOutcome.WAITING)
        await _answer(again, waiting)
        done = await again.run_of(task)
        assert (done.run_id, done.detail) == (left.run_id, '{"option": "approve"}')
        await again.status_of(task, TaskStatus.completed)
        series = [
            t for t in await again.tasks.get_all(include_done=True) if t.series_id == task.series_id
        ]
        assert len(series) == 2, "the next occurrence is made, and made once"
    finally:
        await again.stop()


async def test_a_failed_workflow_is_tried_again_and_the_retry_names_the_run_it_follows(
    rig: Rig,
) -> None:
    task = await _scheduled(rig, "broken", retries=1)

    failed = await rig.run_of(task, RunOutcome.FAILED)
    assert "the source was down" in failed.detail

    async def retry() -> ScheduledTask | None:
        found = [t for t in await rig.tasks.get_all(include_done=True) if t.retry_of]
        return found[0] if found else None

    again = await eventually(retry)
    assert (again.attempt, again.retry_of, again.workflow) == (1, failed.run_id, "broken")


async def test_a_task_naming_a_workflow_that_does_not_exist_fails_saying_so(rig: Rig) -> None:
    task = await _scheduled(rig, "missing")

    run = await rig.run_of(task, RunOutcome.FAILED)

    assert run.detail.startswith("The workflow did not start:")
    assert "'missing' not found" in run.detail
    await rig.status_of(task, TaskStatus.failed)


async def test_a_scheduler_without_sessions_fails_a_workflow_task_saying_why() -> None:
    from igni_core.core.scheduler.bare_launcher import BareRunLauncher

    ran: list[str] = []

    async def execute(description: str) -> str:
        ran.append(description)
        return "done"

    handle = await BareRunLauncher(execute).launch(
        ScheduledTask.new(
            "Nightly", datetime.now(), workflow="nightly", retries=1, attempt=1, retry_of="run-a"
        )
    )
    run = await handle.first_stop()

    assert run.outcome is RunOutcome.FAILED and "session of igni's backend" in run.detail
    assert (run.attempt, run.retry_of) == (1, "run-a")
    assert ran == []


def test_a_minute_cron_in_the_repeated_hour_never_fires_in_the_past() -> None:
    schedule = CronSchedule.parse("* * * * *")
    assert schedule is not None
    # 01:00 UTC on 31 Oct 2027 is 02:00 in Amsterdam for the second time.
    now = datetime(2027, 10, 31, 1, 0, tzinfo=UTC)

    due = schedule.next_in(AMSTERDAM, datetime(2027, 10, 31, 2, 0), now, now=now)

    assert due > now


async def test_a_retry_of_a_retry_keeps_the_count_and_stops_at_it(tmp_path: Path) -> None:
    store = TaskStore(project_dir=tmp_path)
    task = ScheduledTask.new("d", datetime.now(), retries=2, attempt=1, retry_of="run-a")

    (again,) = await _run_once(store, task, RunOutcome.FAILED)

    assert (again.attempt, again.retries) == (2, 2)
    assert await _run_once(TaskStore(project_dir=tmp_path / "x"), again, RunOutcome.FAILED) == []


@pytest.mark.parametrize(
    ("state", "error", "outcome", "detail"),
    [
        ("completed", "", RunOutcome.SUCCEEDED, "plain answer"),
        ("cancelled", "", RunOutcome.FAILED, "The workflow ended cancelled."),
        ("interrupted", "", RunOutcome.FAILED, "The workflow ended interrupted."),
        ("failed", "boom", RunOutcome.FAILED, "boom"),
    ],
)
def test_a_scheduled_workflow_run_ends_as_its_workflow_did(
    state: str, error: str, outcome: RunOutcome, detail: str
) -> None:
    from igni_core.backend.scheduled_run_session import ScheduledRunSession

    run = ScheduledRun.fire(
        task_id="t", occurrence_id="t", session_id="s", title="", mode=TaskRunMode.ASK
    ).model_copy(update={"workflow_run_id": "wf_1"})
    report = SimpleNamespace(state=state, error=error, result="plain answer")
    workflows = SimpleNamespace(read_run=lambda **_: report)
    runtime = SimpleNamespace(workflows=workflows, backend=SimpleNamespace(session=None))
    handle = ScheduledRunSession(
        orchestrator=None,  # type: ignore[arg-type]
        log=None,  # type: ignore[arg-type]
        run=run,
        project_dir=Path("."),
        wait=timedelta(hours=1),
        on_settled=None,  # type: ignore[arg-type]
    )

    ended = handle._from_workflow(runtime)  # type: ignore[arg-type]

    assert (ended.outcome, ended.detail) == (outcome, detail)
