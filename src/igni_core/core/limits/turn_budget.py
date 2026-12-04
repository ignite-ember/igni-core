"""What one turn may still spend.

The budget is the turn's own: the tool calls it may make, the wall
clock it may take and the tokens it may cost. One budget covers the
main agent and every sub-agent it spawns — they share this object, so
a sub-agent's calls are the turn's calls.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from typing import Any

from igni_core.core.config.schemas.limits import LimitsConfig
from igni_core.core.limits.decision import LimitDecision
from igni_core.core.limits.limit_reason import LimitReason
from igni_core.core.limits.loop_detector import LoopDetector
from igni_core.core.limits.messages import (
    ANSWER_NOW,
    STOPPED_AT_LOOP,
    STOPPED_AT_TIME,
    STOPPED_AT_TOKENS,
    STOPPED_AT_TOOL_CALLS,
)


class TurnBudget:
    """The budget of one turn, and the decision it makes about a call."""

    def __init__(self, limits: LimitsConfig, clock: Callable[[], float] = time.monotonic) -> None:
        self._limits = limits
        self._clock = clock
        self._started = clock()
        self._calls = 0
        self._tokens = 0
        self._detector = LoopDetector()
        #: The limit the turn reached; ``None`` while it may still run.
        self._reason: LimitReason | None = None
        #: The tool a loop repeated, as the model called it.
        self._repeated_tool = ""
        #: How long the turn has spent waiting on a person, finished waits only.
        self._waited = 0.0
        #: The waits on a person in progress, and when the first began.
        self._waits = 0
        self._wait_started = 0.0

    # ── What the turn has spent ───────────────────────────────────

    @property
    def limits(self) -> LimitsConfig:
        """The limits this budget runs under."""
        return self._limits

    @property
    def calls(self) -> int:
        """The tool calls the turn has made."""
        return self._calls

    @property
    def tokens(self) -> int:
        """The tokens the turn's model calls have spent."""
        return self._tokens

    @property
    def elapsed_seconds(self) -> float:
        """How long the turn has been running, not counting time spent waiting on a person."""
        waiting = self._clock() - self._wait_started if self._waits else 0.0
        return self._clock() - self._started - self._waited - waiting

    @property
    def waiting(self) -> bool:
        """Whether the turn is waiting on a person right now."""
        return self._waits > 0

    def begin_wait(self) -> None:
        """A wait on a person begins: the turn's clock stops until the last one ends."""
        if self._waits == 0:
            self._wait_started = self._clock()
        self._waits += 1

    def end_wait(self) -> None:
        """A wait begun with :meth:`begin_wait` ended."""
        if self._waits == 0:
            return
        self._waits -= 1
        if self._waits == 0:
            self._waited += self._clock() - self._wait_started

    @property
    def grace_seconds(self) -> float:
        """How long the model may still answer after the wall clock ran out.

        The clock ends the turn's *work*: the model is told at the
        deadline and may answer once more. The grace is what that answer
        may take — a tenth of the turn's own clock, so a turn that hangs
        is still cut soon.
        """
        return max(0.0, self._limits.effective_turn_seconds // 10)

    @property
    def run_timeout(self) -> float | None:
        """How long the run may take: the wall clock, and the grace to answer in.

        ``None`` when the turn has no wall clock.
        """
        remaining = self.remaining_seconds
        if remaining is None:
            return None
        return remaining + self.grace_seconds

    @property
    def remaining_seconds(self) -> float | None:
        """How long the turn may still run; ``None`` when it has no wall clock."""
        seconds = self._limits.effective_turn_seconds
        if seconds <= 0:
            return None
        return max(0.0, seconds - self.elapsed_seconds)

    @property
    def reason(self) -> LimitReason | None:
        """The limit the turn reached, or ``None`` while it may still run."""
        return self._reason

    @property
    def stopped(self) -> bool:
        """Whether the turn has reached one of its limits."""
        return self._reason is not None

    # ── What it decides ───────────────────────────────────────────

    def admit(self, tool: str, args: Mapping[str, Any]) -> LimitDecision:
        """Whether this call may run, and what the model is told when it may not.

        The call that crosses a limit does not run. The model is shown
        the line and may answer once more, in this same turn; a model
        that asks for another call after being told ends the turn there.
        """
        if self._reason is not None:
            return LimitDecision(
                allowed=False,
                reason=self._reason,
                message=self._message(),
                last_chance=False,
            )
        reason = self._limit_reached(tool, args)
        if reason is not None:
            self._reason = reason
            return LimitDecision(
                allowed=False,
                reason=reason,
                message=self._message(),
                last_chance=True,
            )
        self._calls += 1
        return LimitDecision(allowed=True)

    def add_tokens(self, spent: int) -> None:
        """Add what one model call spent to the turn's tokens.

        The server's own count of what the call read and wrote, fed in
        by the runner that hears it.
        """
        self._tokens += max(0, spent)

    def expire(self) -> None:
        """Record that the turn's wall clock ran out.

        The turn's runner ends a turn whose clock ran out; the budget
        says so, so the person is told why the turn ended.
        """
        if self._reason is None:
            self._reason = LimitReason.turn_seconds

    def expire_tokens(self) -> None:
        """Record that the turn passed its token ceiling."""
        if self._reason is None:
            self._reason = LimitReason.turn_tokens

    @property
    def over_token_ceiling(self) -> bool:
        """Whether the turn has passed the token ceiling."""
        return self._limits.max_turn_tokens > 0 and self._tokens >= self._limits.max_turn_tokens

    def person_text(self) -> str:
        """What the person is told when the turn reached a limit."""
        if self._reason is LimitReason.turn_seconds:
            return f"This turn ran for {self._limits.effective_turn_seconds}s and was stopped."
        if self._reason is LimitReason.turn_tokens:
            return f"This turn used {self._tokens:,} tokens and was stopped."
        if self._reason is LimitReason.loop:
            return "This turn repeated the same tool call and was stopped."
        return f"This turn made {self._calls} tool calls and was stopped."

    # ── Private ───────────────────────────────────────────────────

    def _limit_reached(self, tool: str, args: Mapping[str, Any]) -> LimitReason | None:
        """Which limit this call crosses, if any.

        When several trip on the same call the tool-call limit wins, then
        the loop, then the tokens, then the time.
        """
        limits = self._limits
        seconds = limits.effective_turn_seconds
        tripped = {
            LimitReason.tool_calls: self._calls >= limits.max_tool_calls,
            LimitReason.loop: limits.detect_loops and self._detector.repeat(tool, args),
            LimitReason.turn_tokens: 0 < limits.max_turn_tokens <= self._tokens,
            LimitReason.turn_seconds: seconds > 0 and self.elapsed_seconds >= seconds,
        }
        if tripped[LimitReason.loop]:
            self._repeated_tool = tool
        return next((reason for reason, hit in tripped.items() if hit), None)

    def _message(self) -> str:
        """The line the model is shown: the one for the limit that tripped."""
        limits = self._limits
        if self._reason is LimitReason.loop:
            first = STOPPED_AT_LOOP.format(tool=self._repeated_tool)
        elif self._reason is LimitReason.turn_tokens:
            first = STOPPED_AT_TOKENS.format(limit=f"{limits.max_turn_tokens:,}")
        elif self._reason is LimitReason.turn_seconds:
            first = STOPPED_AT_TIME.format(limit=limits.effective_turn_seconds)
        else:
            first = STOPPED_AT_TOOL_CALLS.format(limit=limits.max_tool_calls)
        return f"{first}\n{ANSWER_NOW}"
