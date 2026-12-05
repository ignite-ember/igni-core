"""What a call to the decisions service asked and got, in counts and names only."""

from __future__ import annotations

from pydantic import BaseModel, Field


class CallFacts(BaseModel):
    """The checkpoints, priority and sizes of one call; never its texts."""

    checkpoints: list[str] = Field(default_factory=list)
    priority: str = ""
    questions: int = 0
    contexts: int = 0
    #: Laya read only part of a context.
    truncated: bool = False

    @property
    def checkpoint(self) -> str:
        """One attribute value for the checkpoints, comma separated."""
        return ",".join(self.checkpoints)


__all__ = ["CallFacts"]
