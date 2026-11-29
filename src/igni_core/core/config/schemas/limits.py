"""``LimitsConfig`` — the ``limits`` block of ``Settings``.

What one turn may spend: the tool calls it may make, the wall clock it
may take, the tokens it may cost, and whether a repeated call ends it.
The four live in one block because they answer one question — how long
may a turn run — and the turn's budget reads them together.
"""

from __future__ import annotations

from pydantic import BaseModel, PrivateAttr


class LimitsConfig(BaseModel):
    #: The most tool calls one turn may make. The main agent's calls and
    #: every sub-agent's count against the same number.
    max_tool_calls: int = 40
    #: The wall clock for one turn, in seconds. Unset, it is
    #: ``models.max_run_timeout``; set, it wins over that timeout.
    max_turn_seconds: int | None = None
    #: The token ceiling for one turn; ``0`` means no ceiling.
    max_turn_tokens: int = 0
    #: Whether a turn ends when the same tool is called again with the
    #: same arguments.
    detect_loops: bool = True

    #: ``models.max_run_timeout``, recorded by ``Settings``. Private so the
    #: merge never sees it as a value someone set.
    _fallback_seconds: int = PrivateAttr(default=300)

    @property
    def effective_turn_seconds(self) -> int:
        """The wall clock a turn runs under: the block's own, else the model timeout."""
        if self.max_turn_seconds is not None:
            return self.max_turn_seconds
        return self._fallback_seconds

    def set_fallback_seconds(self, seconds: int) -> None:
        """Record ``models.max_run_timeout`` as the wall clock for an unset block."""
        self._fallback_seconds = seconds
