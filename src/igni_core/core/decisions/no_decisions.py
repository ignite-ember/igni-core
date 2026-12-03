"""The endpoint of an igni that runs no decisions service of its own and was given none."""

from __future__ import annotations

from typing import TYPE_CHECKING

from igni_core.core.decisions.schemas import DecisionsUnavailable

if TYPE_CHECKING:
    from igni_core.core.decisions.endpoints import Connection


class NoDecisions:
    """Refuses at once: nothing is started, downloaded or asked."""

    def __init__(self, reason: str) -> None:
        self._reason = reason

    def connection(self) -> Connection:
        raise DecisionsUnavailable(self._reason)

    def lost(self) -> None:
        return None


__all__ = ["NoDecisions"]
