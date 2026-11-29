"""What one turn may spend, and what happens when it may not spend more.

The pieces:

* :class:`~igni_core.core.limits.turn_budget.TurnBudget` — the budget of
  one turn: its calls, its wall clock, its tokens, and the decision it
  makes about a call.
* :class:`~igni_core.core.limits.loop_detector.LoopDetector` — whether a
  call repeats a recent one.
* :class:`~igni_core.core.limits.tool_gate.ToolLimitGate` — the gate
  every tool call passes before it runs.
* :mod:`~igni_core.core.limits.current_turn` — the turn in flight, as
  the tool hooks find it.
* :class:`~igni_core.core.limits.limit_reason.LimitReason` — the limit a
  turn reached.
"""

from igni_core.core.limits.current_turn import current, turn
from igni_core.core.limits.decision import LimitDecision
from igni_core.core.limits.limit_reason import LimitReason
from igni_core.core.limits.loop_detector import LoopDetector
from igni_core.core.limits.messages import STOPPED_AT_LIMIT
from igni_core.core.limits.tool_gate import ToolLimitGate
from igni_core.core.limits.turn_budget import TurnBudget

__all__ = [
    "STOPPED_AT_LIMIT",
    "LimitDecision",
    "LimitReason",
    "LoopDetector",
    "ToolLimitGate",
    "TurnBudget",
    "current",
    "turn",
]
