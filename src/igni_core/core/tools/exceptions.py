"""The failure a spawned agent's stream raises."""

from __future__ import annotations


class SubAgentRunUnfinished(Exception):
    """The spawned run ended cancelled or still paused; ``reason`` says how."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


__all__ = ["SubAgentRunUnfinished"]
