"""The gate a tool call passes before it runs."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from agno.exceptions import RunCancelledException

from igni_core.core.limits.turn_budget import TurnBudget


class ToolLimitGate:
    """The gate every tool call passes, in the main agent and in every sub-agent.

    A call that may run returns ``None``. A call that may not returns the
    line the model is shown — the turn's last chance, after which the
    model answers and the turn ends. A model that asks for another call
    after being told does not get one: the raised
    ``RunCancelledException`` ends the run there and now, which is what
    agno's own cancellation does.
    """

    def check(self, budget: TurnBudget | None, tool: str, args: Mapping[str, Any]) -> str | None:
        """The line the model must be shown, or ``None`` when the call may run."""
        if budget is None:
            return None
        decision = budget.admit(tool, args)
        if decision.allowed:
            return None
        if decision.last_chance:
            return decision.message
        raise RunCancelledException(budget.person_text())
