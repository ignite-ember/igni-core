"""How one run of a scheduled task ended, or that it has not yet."""

from __future__ import annotations

from enum import StrEnum


class RunOutcome(StrEnum):
    """Where one run of a scheduled task stands."""

    #: Working now.
    RUNNING = "running"
    #: Finished its turn.
    SUCCEEDED = "succeeded"
    #: Failed, timed out, was stopped, or igni stopped under it.
    FAILED = "failed"
    #: Paused in its session on an approval only the person can give.
    WAITING = "waiting"
    #: Nobody answered its approval in time, so it ended.
    GAVE_UP = "gave_up"

    @property
    def is_final(self) -> bool:
        """Whether the run is over: nothing about it changes from here."""
        return self in (RunOutcome.SUCCEEDED, RunOutcome.FAILED, RunOutcome.GAVE_UP)

    @property
    def label(self) -> str:
        """The words the person reads for it."""
        return _LABELS[self]


_LABELS: dict[RunOutcome, str] = {
    RunOutcome.RUNNING: "running",
    RunOutcome.SUCCEEDED: "succeeded",
    RunOutcome.FAILED: "failed",
    RunOutcome.WAITING: "waiting on you",
    RunOutcome.GAVE_UP: "gave up",
}


__all__ = ["RunOutcome"]
