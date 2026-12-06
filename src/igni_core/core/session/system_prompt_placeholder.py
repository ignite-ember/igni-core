"""A stored run's system prompt, kept as its length instead of its text.

The model is never shown a stored system message (Agno's history leaves
the system role out); igni only reads its length, so that is what stays.
"""

from __future__ import annotations

from typing import Any

from agno.models.message import Message


class SystemPromptPlaceholder:
    """Makes and reads the size-only stand-in for a stored system message."""

    CHARS_KEY = "igni_system_prompt_chars"
    """The ``provider_data`` key the prompt's length is kept under."""

    @classmethod
    def of(cls, message: Message) -> Message:
        """``message`` without its text when it is a system prompt, else ``message`` itself."""
        if not cls._is_prompt(message):
            return message
        assert isinstance(message.content, str)
        kept = dict(message.provider_data or {})
        kept[cls.CHARS_KEY] = len(message.content)
        return message.model_copy(update={"content": None, "provider_data": kept})

    @classmethod
    def stored_chars(cls, message: Any) -> int | None:
        """The prompt length a placeholder keeps; ``None`` for any other message."""
        if getattr(message, "role", None) != "system" or getattr(message, "content", None):
            return None
        provider_data = getattr(message, "provider_data", None)
        if not isinstance(provider_data, dict):
            return None
        chars = provider_data.get(cls.CHARS_KEY)
        return chars if isinstance(chars, int) and not isinstance(chars, bool) else None

    @staticmethod
    def _is_prompt(message: Message) -> bool:
        """A plain-text system message: the prompt Agno built, and nothing else."""
        return (
            message.role == "system"
            and isinstance(message.content, str)
            and bool(message.content)
            and not message.compressed_content
            and not message.tool_calls
            and not (message.images or message.audio or message.videos or message.files)
        )


__all__ = ["SystemPromptPlaceholder"]
