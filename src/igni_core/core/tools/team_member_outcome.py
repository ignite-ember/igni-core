"""How one member of a team ended its run."""

from __future__ import annotations

from pydantic import BaseModel

from igni_core.core.tools.orchestrate_symbols import SUB_AGENT_ERROR


class TeamMemberOutcome(BaseModel):
    """One member's answer, or the error its run failed with."""

    name: str
    """The member's agent name."""
    content: str = ""
    """The member's final answer, once its run completed."""
    streamed: str = ""
    """Every piece of text the member streamed, across a pause and its continuation."""
    error: str = ""
    """Why the member's run failed; empty while it has not."""
    error_type: str = ""
    """The failure's type, as Agno reports it."""

    @property
    def failed(self) -> bool:
        """Whether the member's run failed."""
        return bool(self.error)

    @property
    def answer(self) -> str:
        """What the member wrote: all it streamed, else the answer it completed with."""
        return self.streamed or self.content

    def error_line(self) -> str:
        """The failure, in the words a failed ``spawn_agent`` answers with."""
        return SUB_AGENT_ERROR.format(name=self.name, error=self.error)

    def answer_block(self) -> str:
        """The member's answer, headed as a ``spawn_agent`` result heads its own."""
        return f"[Agent: {self.name}]\nResponse:\n{self.answer}"


__all__ = ["TeamMemberOutcome"]
