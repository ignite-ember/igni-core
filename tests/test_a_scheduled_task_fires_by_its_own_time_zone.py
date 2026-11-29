"""A scheduled task's time is read in its own zone, daylight saving included.

``scheduled_at`` used to be the machine's naive local time, which on a cloud
VM is UTC: "at 9am" fired at 9am UTC. A task now keeps the IANA zone it was
made in — the person's, as their app reported it (``set_time_zone``), else
the machine's — and fires when that zone's wall clock says so. Daily and
weekly tasks keep their wall time across a daylight-saving change; minutes
and hours are elapsed time. Tasks written before kept the machine's local
time, so the migration gives them the machine's zone.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config

from igni_core.backend.cmd_schedule import ScheduleCommand
from igni_core.backend.rpc_handlers.scheduler import SchedulerRpcHandler, TimeZoneArgs
from igni_core.core.db import migrations as migrations_module
from igni_core.core.scheduler.models import ScheduledTask
from igni_core.core.scheduler.person_zone import PersonTimeZone
from igni_core.core.scheduler.store import TaskStore
from igni_core.core.scheduler.task_zone import TaskTimeZone
from igni_core.core.tools.schedule import ScheduleTools

NEW_YORK = "America/New_York"
AMSTERDAM = "Europe/Amsterdam"


def _utc(*parts: int) -> datetime:
    return datetime(*parts, tzinfo=UTC)


# ── The zone ─────────────────────────────────────────────────────


def test_a_wall_time_reads_in_its_zone() -> None:
    zone = TaskTimeZone(name="Asia/Tokyo")
    assert zone.to_utc(datetime(2026, 11, 29, 9, 0)) == _utc(2026, 11, 29, 0, 0)
    assert zone.to_wall(_utc(2026, 11, 29, 0, 0)) == datetime(2026, 11, 29, 9, 0)


def test_a_skipped_wall_time_reads_as_the_hour_after() -> None:
    """02:30 on the spring-forward night does not exist in Amsterdam: it is 03:30 CEST."""
    zone = TaskTimeZone(name=AMSTERDAM)
    assert zone.to_utc(datetime(2026, 3, 29, 2, 30)) == _utc(2026, 3, 29, 1, 30)


def test_a_repeated_wall_time_is_its_first_unless_folded() -> None:
    zone = TaskTimeZone(name=NEW_YORK)
    assert zone.to_utc(datetime(2026, 11, 1, 1, 30)) == _utc(2026, 11, 1, 5, 30)
    assert zone.to_utc(datetime(2026, 11, 1, 1, 30, fold=1)) == _utc(2026, 11, 1, 6, 30)


def test_an_unknown_zone_is_refused_and_named_falls_back_to_the_machine() -> None:
    with pytest.raises(ValueError):
        TaskTimeZone(name="Mars/Olympus_Mons")
    assert TaskTimeZone.named("Mars/Olympus_Mons") == TaskTimeZone.machine()
    assert TaskTimeZone.named("") == TaskTimeZone.machine()
    assert TaskTimeZone.named(NEW_YORK).name == NEW_YORK


def test_a_task_s_instant_is_its_wall_time_in_its_zone() -> None:
    task = ScheduledTask.new("nightly", datetime(2026, 11, 29, 9, 0), time_zone="Asia/Tokyo")
    assert task.due_at == _utc(2026, 11, 29, 0, 0)
    assert ScheduledTask.new("x", datetime(2026, 1, 1), time_zone="Nowhere/Land").time_zone == (
        TaskTimeZone.machine().name
    )


# ── Recurrence across daylight saving ────────────────────────────


def test_a_daily_task_keeps_its_wall_time_across_the_fall_back() -> None:
    task = ScheduledTask.new(
        "standup", datetime(2026, 10, 31, 9, 0), "every 1 days", time_zone=NEW_YORK
    )
    assert task.due_at == _utc(2026, 10, 31, 13, 0)  # EDT

    nxt = task.next_occurrence(_utc(2026, 10, 31, 13, 5))

    assert nxt is not None
    assert nxt.scheduled_at == datetime(2026, 11, 1, 9, 0)
    assert nxt.due_at == _utc(2026, 11, 1, 14, 0), "9am EST is an hour later in UTC"


def test_a_daily_task_keeps_its_wall_time_across_the_spring_forward() -> None:
    task = ScheduledTask.new(
        "backup", datetime(2026, 3, 28, 9, 0), "every 1 days", time_zone=AMSTERDAM
    )
    nxt = task.next_occurrence(_utc(2026, 3, 28, 8, 5))
    assert nxt is not None
    assert (nxt.scheduled_at, nxt.due_at) == (datetime(2026, 3, 29, 9, 0), _utc(2026, 3, 29, 7, 0))


def test_an_hourly_task_counts_elapsed_hours_through_the_repeated_hour() -> None:
    task = ScheduledTask.new(
        "ping", datetime(2026, 11, 1, 0, 30), "every 1 hours", time_zone=NEW_YORK
    )
    seen = []
    for _ in range(3):
        nxt = task.next_occurrence(task.due)
        assert nxt is not None
        seen.append(nxt.due)
        task = nxt
    assert seen == [_utc(2026, 11, 1, 5, 30), _utc(2026, 11, 1, 6, 30), _utc(2026, 11, 1, 7, 30)]


def test_missed_occurrences_collapse_into_the_next_one_in_the_future() -> None:
    task = ScheduledTask.new(
        "standup", datetime(2026, 10, 20, 9, 0), "every 1 days", time_zone=NEW_YORK
    )
    nxt = task.next_occurrence(_utc(2026, 11, 3, 15, 0))
    assert nxt is not None and nxt.due_at == _utc(2026, 11, 4, 14, 0)


# ── The store compares instants ──────────────────────────────────


async def test_a_task_is_due_by_its_own_zone_s_clock(tmp_path: Path) -> None:
    store = TaskStore(db_path=tmp_path / "state.db")
    now = datetime.now(UTC)
    # The same wall time: an hour ago read in UTC, four hours ahead read in New York.
    wall = (now - timedelta(hours=1)).replace(tzinfo=None)
    due = ScheduledTask.new("in utc", wall, time_zone="UTC")
    later = ScheduledTask.new("in new york", wall, time_zone=NEW_YORK)
    await store.add(due)
    await store.add(later)

    assert [t.id for t in await store.get_due_tasks()] == [due.id]
    assert await store.next_pending_at() == due.due_at
    read = await store.get(later.id)
    assert read is not None and read.due_at == later.due_at and read.time_zone == NEW_YORK


# ── New tasks take the person's zone ─────────────────────────────


async def test_the_person_s_zone_reaches_the_tasks_the_agent_and_the_command_make(
    tmp_path: Path,
) -> None:
    handler = SchedulerRpcHandler.__new__(SchedulerRpcHandler)
    said = handler.set_time_zone(TimeZoneArgs(time_zone="Asia/Tokyo"))
    assert said.time_zone == "Asia/Tokyo"

    store = TaskStore(db_path=tmp_path / "state.db")
    await ScheduleTools(store=store).schedule_task("water the plants", "daily at 9am")
    (made,) = await store.get_all()
    assert made.time_zone == "Asia/Tokyo"
    assert (made.scheduled_at.hour, made.scheduled_at.minute) == (9, 0)
    assert made.due_at is not None and made.due_at.astimezone(ZoneInfo("Asia/Tokyo")).hour == 9

    command = ScheduleCommand(_Session(tmp_path / "project"))  # type: ignore[arg-type]
    await command.dispatch("feed the cat at 7pm")
    (fed,) = [t for t in await command._store.get_all() if t.description == "feed the cat"]
    assert fed.time_zone == "Asia/Tokyo" and fed.scheduled_at.hour == 19


def test_an_unknown_zone_from_a_client_is_refused() -> None:
    handler = SchedulerRpcHandler.__new__(SchedulerRpcHandler)
    with pytest.raises(ValueError):
        handler.set_time_zone(TimeZoneArgs(time_zone="Nowhere/Land"))
    assert PersonTimeZone.shared().current() == TaskTimeZone.machine()


class _Session:
    def __init__(self, project_dir: Path) -> None:
        project_dir.mkdir(parents=True, exist_ok=True)
        self.project_dir = project_dir


# ── Tasks from before take the machine's zone ───────────────────


def test_the_migration_gives_existing_tasks_the_machine_s_zone(tmp_path: Path) -> None:
    db = tmp_path / "state.db"
    config = Config(str(Path(migrations_module.__file__).resolve().parents[2] / "alembic.ini"))
    config.set_main_option(
        "script_location", str(Path(migrations_module.__file__).resolve().parents[2] / "migrations")
    )
    config.set_main_option("sqlalchemy.url", f"sqlite:///{db}")
    config.attributes["configure_logging"] = False
    command.upgrade(config, "c8e4f2a6b9d1")
    engine = sa.create_engine(f"sqlite:///{db}")
    wall = datetime(2026, 7, 1, 9, 0)
    with engine.begin() as connection:
        connection.execute(
            sa.text(
                "INSERT INTO scheduler_tasks (id, description, scheduled_at, created_at) "
                "VALUES ('old1', 'nightly', :at, :at)"
            ),
            {"at": wall.isoformat(sep=" ")},
        )

    command.upgrade(config, "head")

    with engine.connect() as connection:
        row = connection.execute(
            sa.text("SELECT series_id, permission_mode, time_zone, due_at FROM scheduler_tasks")
        ).one()
    engine.dispose()
    machine = TaskTimeZone.machine()
    assert row.series_id == "old1"
    assert row.permission_mode == "default"
    assert row.time_zone == machine.name
    assert datetime.fromisoformat(str(row.due_at)) == machine.to_utc(wall).replace(tzinfo=None)


def test_a_daily_task_s_next_instant_is_never_in_the_past_during_the_repeated_hour() -> None:
    """At 01:15 EST, the second pass of the hour, today's 01:30 EDT has already gone by."""
    task = ScheduledTask.new(
        "night job", datetime(2026, 10, 31, 1, 30), "every 1 days", time_zone=NEW_YORK
    )
    now = _utc(2026, 11, 1, 6, 15)

    nxt = task.next_occurrence(now)

    assert nxt is not None and nxt.due > now
    assert nxt.scheduled_at == datetime(2026, 11, 2, 1, 30)
