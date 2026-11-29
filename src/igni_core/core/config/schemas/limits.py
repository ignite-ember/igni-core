"""``LimitsConfig`` — the ``limits`` block of ``Settings``.

What one turn may spend: the tool calls it may make, the wall clock it
may take, the tokens it may cost, and whether a repeated call ends it.
The four live in one block because they answer one question — how long
may a turn run — and the turn's budget reads them together.
"""

from __future__ import annotations

from pydantic import BaseModel


class LimitsConfig(BaseModel):
    #: The most tool calls one turn may make. The main agent's calls and
    #: every sub-agent's count against the same number.
    max_tool_calls: int = 40
    #: The wall clock for one turn, in seconds. ``models.max_run_timeout``
    #: is the fallback, so a config written before this block still
    #: bounds its turns; a config that sets both takes the timeout.
    max_turn_seconds: int = 300
    #: The token ceiling for one turn; ``0`` means no ceiling.
    max_turn_tokens: int = 0
    #: Whether a turn ends when the same tool is called again with the
    #: same arguments.
    detect_loops: bool = True
