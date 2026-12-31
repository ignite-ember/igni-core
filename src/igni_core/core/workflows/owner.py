"""Which igni works on a durable run, and whether it still does.

Two igni processes can share a project's database: a second one on the
desktop, another VM in the cloud. A run marked running belongs to the one
that marked it, so an igni that starts must not take a run another is
working on. A run is abandoned when its owner let it go (igni closed),
when its owner's process on this machine is gone, or when its heartbeat has
not moved for :data:`SILENCE_SECONDS` of the time *this* igni has been
awake to watch it: comparing two clocks would call a run abandoned the
moment a laptop, or a suspended VM, comes back.
"""

from __future__ import annotations

import os
import time
import uuid
from collections.abc import Callable

from igni_core.core.tools.orphan_process import OrphanProcess
from igni_core.core.workflows.records import DurableRun

#: How long a heartbeat may stand still before its run counts as abandoned.
SILENCE_SECONDS = 60.0


class RunOwner:
    """This process, as the owner of durable runs."""

    #: One per process: a pid alone is used again.
    ID = f"{os.getpid()}:{uuid.uuid4().hex[:12]}"

    @staticmethod
    def pid_of(owner: str) -> int | None:
        pid, _, _ = owner.partition(":")
        return int(pid) if pid.isdigit() else None


class AbandonedRuns:
    """Tells the abandoned runs among those marked running, look after look."""

    def __init__(
        self,
        *,
        same_machine: bool,
        clock: Callable[[], float] = time.monotonic,
        alive: Callable[[int], bool] = OrphanProcess.probe_alive,
    ) -> None:
        #: Whether every owner is a process of this machine (a desktop's own database).
        self._same_machine = same_machine
        self._clock = clock
        self._alive = alive
        #: Each run's claim and heartbeat, and when this igni first saw them so.
        self._seen: dict[str, tuple[tuple[int, int], float]] = {}

    def is_abandoned(self, run: DurableRun, *, live_here: bool) -> bool:
        """Whether nobody works on ``run``; ``live_here`` says whether this process does."""
        if live_here:
            self._seen.pop(run.workflow_run_id, None)
            return False
        if run.owner in ("", RunOwner.ID):
            return True
        pid = RunOwner.pid_of(run.owner)
        if self._same_machine and pid is not None and not self._alive(pid):
            return True
        now = self._clock()
        mark = (run.claim, run.heartbeat)
        seen = self._seen.get(run.workflow_run_id)
        if seen is None or seen[0] != mark:
            self._seen[run.workflow_run_id] = (mark, now)
            return False
        return now - seen[1] >= SILENCE_SECONDS


__all__ = ["SILENCE_SECONDS", "AbandonedRuns", "RunOwner"]
