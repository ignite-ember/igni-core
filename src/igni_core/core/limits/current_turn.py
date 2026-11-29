"""The turn in flight, as the tool hooks find it.

The budget of a turn is shared by the main agent and every sub-agent it
spawns, so it is carried by the context the turn runs in rather than
handed to each hook: a sub-agent's calls happen inside the turn's
context and find the same budget.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from contextvars import ContextVar

from igni_core.core.limits.turn_budget import TurnBudget

CURRENT_TURN: ContextVar[TurnBudget | None] = ContextVar("igni_current_turn", default=None)


@contextlib.contextmanager
def turn(budget: TurnBudget) -> Iterator[TurnBudget]:
    """The turn the work inside belongs to."""
    token = CURRENT_TURN.set(budget)
    try:
        yield budget
    finally:
        # A generator closed from another context cannot reset its token;
        # the context it was set in is gone with it then.
        with contextlib.suppress(ValueError):
            CURRENT_TURN.reset(token)


def current() -> TurnBudget | None:
    """The budget of the turn in flight, or ``None`` outside a turn."""
    return CURRENT_TURN.get()
