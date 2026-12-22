"""A five-field cron expression as a recurrence: ``cron 0 9 * * 1-5``."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import ClassVar

from pydantic import BaseModel, Field

from igni_core.core.scheduler.task_zone import TaskTimeZone

_MONTHS = {
    name: number
    for number, name in enumerate(
        ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"),
        start=1,
    )
}
_DAYS = {
    name: number for number, name in enumerate(("sun", "mon", "tue", "wed", "thu", "fri", "sat"))
}
_PREFIX = re.compile(r"^cron\s+", re.IGNORECASE)


class CronSchedule(BaseModel):
    """When a cron expression fires: minute, hour, day of month, month and day of week.

    Read as Vixie cron reads it: ``*``, ranges, lists, steps, and the
    month and day names; Sunday is ``0`` or ``7``. When both day fields are
    restricted, a day matching either one fires.
    """

    expression: str = Field(description="The five fields, as written.")
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]
    any_day: bool
    any_weekday: bool

    #: How far ahead the next firing is looked for: a leap day is at most 8 years off.
    HORIZON_DAYS: ClassVar[int] = 366 * 8

    @classmethod
    def parse(cls, text: str) -> CronSchedule | None:
        """``cron <five fields>`` (or the bare five fields) as a schedule; ``None`` if it is not one."""
        fields = _PREFIX.sub("", text.strip()).split()
        if len(fields) != 5:
            return None
        no_names: dict[str, int] = {}
        bounds: tuple[tuple[int, int, dict[str, int]], ...] = (
            (0, 59, no_names),
            (0, 23, no_names),
            (1, 31, no_names),
            (1, 12, _MONTHS),
            (0, 7, _DAYS),
        )
        sets: list[frozenset[int]] = []
        for raw, (low, high, names) in zip(fields, bounds, strict=True):
            values = _field(raw.lower(), low, high, names)
            if values is None:
                return None
            sets.append(values)
        minutes, hours, days, months, weekdays = sets
        return cls(
            expression=" ".join(fields),
            minutes=minutes,
            hours=hours,
            days=days,
            months=months,
            weekdays=frozenset(d % 7 for d in weekdays),
            any_day=fields[2] == "*",
            any_weekday=fields[4] == "*",
        )

    def canonical(self) -> str:
        """The string ``ScheduledTask.recurrence`` keeps."""
        return f"cron {self.expression}"

    def next_wall_after(self, wall: datetime) -> datetime | None:
        """The first wall-clock minute after ``wall`` the expression fires on."""
        at = wall.replace(second=0, microsecond=0, tzinfo=None) + timedelta(minutes=1)
        limit = at + timedelta(days=self.HORIZON_DAYS)
        while at < limit:
            if at.month not in self.months:
                at = _first_of_next_month(at)
            elif not self._fires_on(at):
                at = (at + timedelta(days=1)).replace(hour=0, minute=0)
            elif at.hour not in self.hours:
                at = (at + timedelta(hours=1)).replace(minute=0)
            elif at.minute not in self.minutes:
                at += timedelta(minutes=1)
            else:
                return at
        return None

    def next_in(
        self, zone: TaskTimeZone, anchor: datetime, anchor_due: datetime, *, now: datetime
    ) -> datetime:
        """The next firing later than both the last one and ``now``, as a UTC instant."""
        after = max(anchor_due.astimezone(UTC), now.astimezone(UTC))
        wall = zone.to_wall(after)
        while True:
            nxt = self.next_wall_after(wall)
            if nxt is None:
                raise ValueError(f"cron {self.expression!r} never fires again")
            due = zone.to_utc(nxt)
            if due > after:
                return due
            wall = nxt

    def _fires_on(self, at: datetime) -> bool:
        day = at.day in self.days
        weekday = (at.isoweekday() % 7) in self.weekdays
        if self.any_day or self.any_weekday:
            return day and weekday
        return day or weekday


def _field(raw: str, low: int, high: int, names: dict[str, int]) -> frozenset[int] | None:
    """One field's values, or ``None`` when it does not read."""
    values: set[int] = set()
    for part in raw.split(","):
        step = 1
        if "/" in part:
            part, _, step_text = part.partition("/")
            if not step_text.isdigit() or int(step_text) < 1:
                return None
            step = int(step_text)
        if part == "*":
            start, end = low, high
        elif "-" in part:
            first, _, last = part.partition("-")
            start_value, end_value = _value(first, names), _value(last, names)
            if start_value is None or end_value is None:
                return None
            start, end = start_value, end_value
        else:
            single = _value(part, names)
            if single is None:
                return None
            start, end = single, (high if step > 1 else single)
        if not low <= start <= end <= high:
            return None
        values.update(range(start, end + 1, step))
    return frozenset(values) or None


def _value(text: str, names: dict[str, int]) -> int | None:
    if text.isdigit():
        return int(text)
    return names.get(text)


def _first_of_next_month(at: datetime) -> datetime:
    year, month = (at.year + 1, 1) if at.month == 12 else (at.year, at.month + 1)
    return at.replace(year=year, month=month, day=1, hour=0, minute=0)


__all__ = ["CronSchedule"]
