"""What passes between the scheduler and the host it runs in.

The host may **hold** due runs, with a reason — a cloud VM whose person
must sign in again holds them instead of letting each fail — and
**release** them, which wakes the scheduler to run what waited. The
scheduler **reports** after each check whether tasks are pending and how
many due runs are held, and says how each run **ended**. One per process
(:meth:`SchedulerSignals.shared`), as the scheduler's runner is.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from typing import ClassVar

logger = logging.getLogger(__name__)


class SchedulerSignals:
    """Holds and releases due runs; hears what is pending and how runs end."""

    _shared: ClassVar[SchedulerSignals | None] = None

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._held = ""
        self._pending = False
        self._waiting = 0
        self._on_release: list[Callable[[], None]] = []
        self._on_report: list[Callable[[], None]] = []
        self._on_ran: list[Callable[[bool], None]] = []

    @classmethod
    def shared(cls) -> SchedulerSignals:
        if cls._shared is None:
            cls._shared = cls()
        return cls._shared

    @classmethod
    def reset_shared(cls) -> None:
        """Fresh signals; for tests."""
        cls._shared = None

    @property
    def held(self) -> str:
        """Why due runs are held; empty while they run."""
        return self._held

    @property
    def pending(self) -> bool:
        """Whether any task is pending, as the last check found."""
        return self._pending

    @property
    def waiting(self) -> int:
        """How many due runs the last check held."""
        return self._waiting

    def hold(self, reason: str) -> None:
        """Leave due runs pending until :meth:`release`."""
        with self._lock:
            self._held = reason or "held"

    def release(self) -> None:
        """Run what is due again; the scheduler is woken if anything was held."""
        with self._lock:
            was, self._held = self._held, ""
        if was:
            self._tell(self._on_release)

    def report(self, *, pending: bool, waiting: int) -> None:
        """The scheduler's word after a check; listeners hear only a change."""
        with self._lock:
            changed = (pending, waiting) != (self._pending, self._waiting)
            self._pending, self._waiting = pending, waiting
        if changed:
            self._tell(self._on_report)

    def ran(self, succeeded: bool) -> None:
        """A run ended, and whether it succeeded."""
        for listener in list(self._on_ran):
            try:
                listener(succeeded)
            except Exception:
                logger.exception("a listener to a scheduled run's end failed")

    def on_release(self, listener: Callable[[], None]) -> None:
        self._on_release.append(listener)

    def off_release(self, listener: Callable[[], None]) -> None:
        if listener in self._on_release:
            self._on_release.remove(listener)

    def on_report(self, listener: Callable[[], None]) -> None:
        self._on_report.append(listener)

    def off_report(self, listener: Callable[[], None]) -> None:
        if listener in self._on_report:
            self._on_report.remove(listener)

    def on_ran(self, listener: Callable[[bool], None]) -> None:
        self._on_ran.append(listener)

    def off_ran(self, listener: Callable[[bool], None]) -> None:
        if listener in self._on_ran:
            self._on_ran.remove(listener)

    @staticmethod
    def _tell(listeners: list[Callable[[], None]]) -> None:
        for listener in list(listeners):
            try:
                listener()
            except Exception:
                logger.exception("a scheduler signal's listener failed")


__all__ = ["SchedulerSignals"]
