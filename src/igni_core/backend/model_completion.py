"""One answer from the model in use, for an extension: a prompt in, the text out.

No tools, no session, no history and no instructions of igni's own: the
model reads the extension's prompt and nothing else, so it can only
answer. The model is the one the session runs on, reached as the
session reaches it (its key, igni server in the cloud).
"""

from __future__ import annotations

from collections.abc import Callable

from agno.agent import Agent
from agno.run import agent as agent_events

from igni_core.core.agno_telemetry import AgnoTelemetry
from igni_core.core.config.models import ModelRegistry
from igni_core.core.config.settings import Settings

#: The name the call runs under in igni's model logs.
COMPLETION_AGENT_NAME = "_extension_completion"


class CompletionFailed(RuntimeError):
    """The model answered with an error, or was cancelled, instead of text."""


class ModelCompletion:
    """The model in use, asked once with no tools."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    async def run(self, prompt: str, on_text: Callable[[str], None]) -> str:
        """The model's whole answer to ``prompt``; ``on_text`` hears each piece as it streams."""
        agent = Agent(
            name=COMPLETION_AGENT_NAME,
            model=ModelRegistry(self._settings).get_model(),
            markdown=False,
            telemetry=AgnoTelemetry.CONSTRUCTOR_VALUE,
        )
        written: list[str] = []
        final = ""
        async for event in agent.arun(prompt, stream=True):
            if isinstance(event, agent_events.RunContentEvent):
                piece = event.content if isinstance(event.content, str) else ""
                if piece:
                    written.append(piece)
                    on_text(piece)
            elif isinstance(event, agent_events.RunErrorEvent):
                raise CompletionFailed(str(event.content or "the model answered with an error"))
            elif isinstance(event, agent_events.RunCancelledEvent):
                raise CompletionFailed(event.reason or "the model's answer was cancelled")
            elif isinstance(event, agent_events.RunCompletedEvent) and isinstance(
                event.content, str
            ):
                final = event.content
        return "".join(written) or final


__all__ = ["COMPLETION_AGENT_NAME", "CompletionFailed", "ModelCompletion"]
