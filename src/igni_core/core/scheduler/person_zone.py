"""The person's time zone, as their app last said it: what new tasks are read in."""

from __future__ import annotations

import threading
from typing import ClassVar

from igni_core.core.scheduler.task_zone import TaskTimeZone


class PersonTimeZone:
    """The zone the person's client reported (``set_time_zone``); the machine's until then."""

    _shared: ClassVar[PersonTimeZone | None] = None
    _lock: ClassVar[threading.Lock] = threading.Lock()

    def __init__(self) -> None:
        self._zone: TaskTimeZone | None = None

    @classmethod
    def shared(cls) -> PersonTimeZone:
        """The process's one record."""
        with cls._lock:
            if cls._shared is None:
                cls._shared = cls()
            return cls._shared

    def set(self, name: str) -> TaskTimeZone:
        """Record ``name`` as the person's zone; raises ``ValueError`` for an unknown one."""
        zone = TaskTimeZone(name=name)
        self._zone = zone
        return zone

    def clear(self) -> None:
        """Forget the person's zone: new tasks fall back to the machine's."""
        self._zone = None

    def current(self) -> TaskTimeZone:
        """The person's zone, or the machine's when no client has said."""
        return self._zone if self._zone is not None else TaskTimeZone.machine()


__all__ = ["PersonTimeZone"]
