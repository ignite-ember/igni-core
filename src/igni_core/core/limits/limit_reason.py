"""Why a turn stopped."""

from __future__ import annotations

from enum import StrEnum


class LimitReason(StrEnum):
    """The limit a turn reached.

    ``tool_calls`` is the budget of calls, ``turn_seconds`` the wall
    clock, ``turn_tokens`` the token ceiling and ``loop`` the repeated
    call — the four answers the ``limits`` block gives.
    """

    tool_calls = "tool_calls"
    turn_seconds = "turn_seconds"
    turn_tokens = "turn_tokens"
    loop = "loop"
