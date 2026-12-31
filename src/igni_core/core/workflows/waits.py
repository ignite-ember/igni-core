"""What a durable run waits for: a person's answer, or a time."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

#: The kinds of step that wait instead of work. One cut off is still open,
#: never uncertain: nothing was being done.
WAIT_KINDS: frozenset[str] = frozenset({"ask", "wait"})

#: How long a question waits unless its script says: as an approval does.
DEFAULT_ASK_SECONDS = 24 * 60 * 60

MAX_TITLE_CHARS = 500
MAX_BODY_CHARS = 256 * 1024
MAX_OPTIONS = 6
MAX_OPTION_CHARS = 100
MAX_COMMENT_CHARS = 20_000


class WaitState(StrEnum):
    """Where a wait stands."""

    OPEN = "open"
    #: Answered, or what it waited for came.
    RESOLVED = "resolved"
    EXPIRED = "expired"
    #: The run ended first.
    CANCELLED = "cancelled"


class WaitRequest(BaseModel):
    """What the script asked to wait for, as its runtime announces it."""

    model_config = ConfigDict(extra="ignore")

    kind: Literal["ask", "wait"]
    title: str = Field(default="", max_length=MAX_TITLE_CHARS)
    body: str = Field(default="", max_length=MAX_BODY_CHARS)
    options: list[str] = Field(default_factory=list, max_length=MAX_OPTIONS)
    #: The time waited for, in Unix milliseconds, and its place among the conditions.
    until: int | None = None
    until_index: int = 0
    timeout_seconds: float | None = Field(default=None, gt=0)
    on_expire: Literal["return", "fail"] = "return"


class WaitAnswer(BaseModel):
    """What a person answered."""

    option: str
    comment: str = ""


class WaitRecord(BaseModel):
    """One wait of a durable run."""

    workflow_run_id: str
    #: The step that waits.
    name: str
    request: WaitRequest
    state: WaitState = WaitState.OPEN
    opened_at: int
    #: When igni has something to do about it: the time waited for, or the expiry.
    due_at: int | None = None
    expires_at: int | None = None
    resolved_at: int | None = None
    answer: WaitAnswer | None = None
    #: Who answered, and through what.
    answered_by: str = ""
    via: str = ""

    @classmethod
    def opened(
        cls, workflow_run_id: str, name: str, request: WaitRequest, *, now: int
    ) -> WaitRecord:
        """A wait that begins now."""
        expires = (
            now + int(request.timeout_seconds * 1000)
            if request.timeout_seconds is not None
            else None
        )
        times = [at for at in (request.until, expires) if at is not None]
        return cls(
            workflow_run_id=workflow_run_id,
            name=name,
            request=request,
            opened_at=now,
            due_at=min(times) if times else None,
            expires_at=expires,
        )

    @property
    def is_open(self) -> bool:
        return self.state is WaitState.OPEN

    @property
    def when_due(self) -> WaitState:
        """What it comes to once ``due_at`` passes: a time that came, or nobody's answer."""
        came = self.request.until is not None and self.request.until == self.due_at
        return WaitState.RESOLVED if came else WaitState.EXPIRED


__all__ = [
    "DEFAULT_ASK_SECONDS",
    "MAX_BODY_CHARS",
    "MAX_COMMENT_CHARS",
    "MAX_OPTIONS",
    "MAX_OPTION_CHARS",
    "MAX_TITLE_CHARS",
    "WAIT_KINDS",
    "WaitAnswer",
    "WaitRecord",
    "WaitRequest",
    "WaitState",
]
