"""The pieces a scheduled run is told by: its mode held to the policy, its record, its title.

Each is a value the person reads — on the Scheduled tasks page, in a run
session's title, in the sidebar — so each is pinned to what it says.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from igni_core.backend.scheduled_run_session import ScheduledRunSession
from igni_core.core.config.permission_eval.mode_policy import ModeFloor, ModePolicy
from igni_core.core.config.permission_eval.schemas import PermissionMode
from igni_core.core.scheduler.models import ScheduledTask
from igni_core.core.scheduler.person_zone import PersonTimeZone
from igni_core.core.scheduler.run_event import ScheduledRunEvent
from igni_core.core.scheduler.run_mode import TaskRunMode
from igni_core.core.scheduler.run_mode_clamp import RunModeClamp
from igni_core.core.scheduler.run_outcome import RunOutcome
from igni_core.core.scheduler.run_record import ScheduledRun
from igni_core.core.scheduler.task_zone import TaskTimeZone
from igni_core.core.session.schemas import ScheduledRunTag, SessionListRow

NO_BYPASS = ModePolicy(allow_bypass=False, bypass_source="group policy")
STRICT_FLOOR = ModePolicy(
    floors=(ModeFloor(mode=PermissionMode.DONT_ASK, source="managed settings"),)
)
PLAN_FLOOR = ModePolicy(floors=(ModeFloor(mode=PermissionMode.PLAN, source="managed settings"),))


# ── The run mode ─────────────────────────────────────────────────


def test_each_run_mode_is_its_permission_mode() -> None:
    assert [(m.label, m.permission_mode) for m in TaskRunMode] == [
        ("Ask", PermissionMode.DEFAULT),
        ("Auto", PermissionMode.BYPASS_PERMISSIONS),
        ("Strict", PermissionMode.DONT_ASK),
    ]


@pytest.mark.parametrize("mode", list(TaskRunMode))
def test_with_no_policy_a_run_takes_its_task_s_mode(mode: TaskRunMode) -> None:
    for policy in (None, ModePolicy()):
        clamp = RunModeClamp.at_fire(mode, policy)
        assert (clamp.effective, clamp.clamped, clamp.note) == (mode.permission_mode, False, "")


def test_a_policy_without_bypass_runs_auto_as_ask() -> None:
    clamp = RunModeClamp.at_fire(TaskRunMode.AUTO, NO_BYPASS)
    assert (clamp.effective, clamp.clamped) == (PermissionMode.DEFAULT, True)
    assert clamp.note == (
        "Your organisation's policy does not allow Auto now, so this run ran as Ask."
    )
    assert RunModeClamp.at_fire(TaskRunMode.ASK, NO_BYPASS).clamped is False
    assert RunModeClamp.at_fire(TaskRunMode.STRICT, NO_BYPASS).clamped is False


def test_a_strict_floor_runs_ask_and_auto_as_strict() -> None:
    for mode in (TaskRunMode.ASK, TaskRunMode.AUTO):
        clamp = RunModeClamp.at_fire(mode, STRICT_FLOOR)
        assert clamp.effective is PermissionMode.DONT_ASK and clamp.clamped
        assert clamp.note.endswith("so this run ran as Strict.")
    assert RunModeClamp.at_fire(TaskRunMode.STRICT, STRICT_FLOOR).clamped is False


def test_a_plan_floor_runs_every_mode_as_plan() -> None:
    clamp = RunModeClamp.at_fire(TaskRunMode.STRICT, PLAN_FLOOR)
    assert (clamp.effective, clamp.note) == (
        PermissionMode.PLAN,
        "Your organisation's policy does not allow Strict now, so this run ran as Plan.",
    )


def test_the_session_s_own_policy_holds_too() -> None:
    clamp = RunModeClamp.at_fire(TaskRunMode.AUTO, None).held_to(NO_BYPASS)
    assert clamp.effective is PermissionMode.DEFAULT and clamp.clamped
    kept = RunModeClamp.at_fire(TaskRunMode.AUTO, None)
    assert kept.held_to(None) is kept and kept.held_to(ModePolicy()) is kept


# ── The outcome and the record ───────────────────────────────────


def test_an_outcome_says_whether_the_run_is_over_and_how() -> None:
    assert [(o.value, o.is_final, o.label) for o in RunOutcome] == [
        ("running", False, "running"),
        ("succeeded", True, "succeeded"),
        ("failed", True, "failed"),
        ("waiting", False, "waiting on you"),
        ("gave_up", True, "gave up"),
    ]


def test_a_record_counts_its_time_and_tokens() -> None:
    fired = datetime(2026, 11, 29, 3, 0, tzinfo=UTC)
    run = ScheduledRun.fire(
        task_id="t", occurrence_id="o", session_id="s", title="x", mode=TaskRunMode.ASK, now=fired
    )
    assert run.run_id.startswith("run-") and run.outcome is RunOutcome.RUNNING
    waiting = run.model_copy(
        update={"outcome": RunOutcome.WAITING, "give_up_at": fired + timedelta(hours=24)}
    )
    over = waiting.model_copy(update={"input_tokens": 120, "output_tokens": 8}).ended(
        RunOutcome.SUCCEEDED, "done", now=fired + timedelta(seconds=90)
    )
    assert (over.duration_seconds, over.tokens, over.detail, over.give_up_at) == (
        90.0,
        128,
        "done",
        None,
    )
    wire = over.model_dump(mode="json")
    assert (wire["duration_seconds"], wire["tokens"], wire["outcome"]) == (90.0, 128, "succeeded")
    assert run.duration_seconds >= 0


def test_an_event_names_its_run_only_when_it_had_a_session() -> None:
    run = ScheduledRun.fire(
        task_id="t", occurrence_id="o", session_id="", title="", mode=TaskRunMode.ASK
    )
    bare = ScheduledRunEvent.of(run, task_id="o", description="d")
    assert (bare.session_id, bare.run_id, bare.succeeded) == ("", "", False)
    own = ScheduledRunEvent.of(
        run.model_copy(update={"session_id": "s1"}).ended(RunOutcome.SUCCEEDED),
        task_id="o",
        description="d",
    )
    assert (own.session_id, own.run_id, own.succeeded) == ("s1", run.run_id, True)


# ── The run session's title and tag ──────────────────────────────


def test_a_run_session_is_titled_after_its_task_and_its_fire_time_in_the_task_s_zone() -> None:
    task = ScheduledTask.new(
        "Water the plants\nall of them", datetime(2026, 11, 29, 9, 0), time_zone="Asia/Tokyo"
    )
    fired = datetime(2026, 11, 28, 18, 0, tzinfo=UTC)  # 03:00 the next day in Tokyo
    assert ScheduledRunSession.titled(task, fired) == "Water the plants · 29 Nov 03:00"

    long = ScheduledTask.new("x" * 80, datetime(2026, 11, 29, 9, 0), time_zone="UTC")
    assert ScheduledRunSession.titled(long, fired) == f"{'x' * 60}… · 28 Nov 18:00"
    blank = ScheduledTask.new("   ", datetime(2026, 11, 29, 9, 0), time_zone="UTC")
    assert ScheduledRunSession.titled(blank, fired) == "Scheduled task · 28 Nov 18:00"
    assert len(ScheduledRunSession.new_session_id()) == 8


def test_a_session_row_carries_its_scheduled_run_tag() -> None:
    tag = ScheduledRunTag(task_id="t1", run_id="run-1", fired_at="2026-11-29T03:00:00+00:00")

    def row(data: object) -> SessionListRow:
        return SessionListRow.from_agno(
            SimpleNamespace(
                session_id="s1",
                runs=[],
                summary=None,
                agent_data=None,
                session_data=data,
                created_at=1,
                updated_at=2,
            )
        )

    tagged = row({"session_name": "n", ScheduledRunTag.KEY: tag.model_dump()})
    assert (tagged.scheduled_task_id, tagged.scheduled_fired_at) == ("t1", tag.fired_at)
    for data in ({"session_name": "n"}, {ScheduledRunTag.KEY: "junk"}, {ScheduledRunTag.KEY: {}}):
        assert (row(data).scheduled_task_id, row(data).scheduled_fired_at) == ("", "")


# ── The person's zone ────────────────────────────────────────────


def test_the_person_s_zone_is_the_machine_s_until_a_client_says() -> None:
    zones = PersonTimeZone.shared()
    assert zones.current() == TaskTimeZone.machine()
    assert zones.set("Asia/Tokyo").name == "Asia/Tokyo"
    assert zones.current().name == "Asia/Tokyo"
    with pytest.raises(ValueError):
        zones.set("Nowhere/Land")
    assert zones.current().name == "Asia/Tokyo", "a bad name changes nothing"
    zones.clear()
    assert zones.current() == TaskTimeZone.machine()
    assert PersonTimeZone.shared() is zones
