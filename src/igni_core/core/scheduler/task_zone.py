"""The time zone a scheduled task's wall-clock times are read in."""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import tzlocal
from pydantic import BaseModel, ConfigDict, field_validator


class TaskTimeZone(BaseModel):
    """An IANA zone, and the conversions between its wall clock and UTC."""

    model_config = ConfigDict(frozen=True)

    name: str

    @field_validator("name")
    @classmethod
    def _known_zone(cls, value: str) -> str:
        """Refuse a name the zone database does not know."""
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown time zone {value!r}") from exc
        return value

    @classmethod
    def machine(cls) -> TaskTimeZone:
        """The zone this machine's clock is set to; UTC when it cannot be told."""
        try:
            return cls(name=tzlocal.get_localzone_name() or "UTC")
        except (ValueError, ZoneInfoNotFoundError):
            return cls(name="UTC")

    @classmethod
    def named(cls, name: str) -> TaskTimeZone:
        """``name``'s zone, or the machine's when ``name`` is empty or unknown."""
        if name:
            try:
                return cls(name=name)
            except ValueError:
                pass
        return cls.machine()

    @property
    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.name)

    def now(self) -> datetime:
        """The wall-clock time in this zone now, naive."""
        return datetime.now(self.zone).replace(tzinfo=None)

    def to_utc(self, wall: datetime) -> datetime:
        """The UTC instant of ``wall`` read in this zone.

        A wall time a spring-forward skips is read with the offset before
        the change (02:30 becomes 03:30 summer time); one a fall-back
        repeats is its first occurrence, unless its ``fold`` says the second.
        """
        if wall.tzinfo is not None:
            return wall.astimezone(UTC)
        return wall.replace(tzinfo=self.zone).astimezone(UTC)

    def to_wall(self, instant: datetime) -> datetime:
        """The naive wall-clock time in this zone at ``instant`` (naive means UTC)."""
        aware = instant if instant.tzinfo is not None else instant.replace(tzinfo=UTC)
        return aware.astimezone(self.zone).replace(tzinfo=None)


__all__ = ["TaskTimeZone"]
