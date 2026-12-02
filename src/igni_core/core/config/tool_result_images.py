"""Images a tool returned, in the form each provider takes beside a tool's result."""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any, ClassVar

from agno.media import Image
from agno.models.message import Message


class ToolResultImages:
    """Puts a tool message's images inside its ``tool_result`` for Anthropic, after the results for Chat Completions; the run's messages are copied, never changed."""

    FOLLOW_UP: ClassVar[str] = "The tool call above generated the attached media."
    """Agno's own words for the user message that carries a tool's media."""
    _ANTHROPIC_TYPES: ClassVar[frozenset[str]] = frozenset(
        {"image/png", "image/jpeg", "image/gif", "image/webp"}
    )

    @classmethod
    def anthropic_call(
        cls, args: tuple[Any, ...], kwargs: dict[str, Any], *, vision: bool
    ) -> tuple[tuple[Any, ...], dict[str, Any]]:
        """``(args, kwargs)`` with each tool message's images inside its result, for a vision model."""
        if not vision:
            return args, kwargs
        return cls._with_messages(args, kwargs, cls.anthropic)

    @classmethod
    def chat_completions_call(
        cls, args: tuple[Any, ...], kwargs: dict[str, Any], *, vision: bool
    ) -> tuple[tuple[Any, ...], dict[str, Any]]:
        """``(args, kwargs)`` with tool messages' images moved out, after the results for a vision model."""
        return cls._with_messages(
            args, kwargs, lambda messages: cls.chat_completions(messages, vision=vision)
        )

    @classmethod
    def anthropic(cls, messages: list[Any]) -> list[Any]:
        """``messages`` with each tool message's images as image blocks in its result."""
        if not any(cls._carries_images(m) for m in messages):
            return messages
        return [cls._as_blocks(m) if cls._carries_images(m) else m for m in messages]

    @classmethod
    def chat_completions(cls, messages: list[Any], *, vision: bool) -> list[Any]:
        """``messages`` with no images on a tool message; a vision model gets them in a user message after the results."""
        if not any(cls._carries_images(m) for m in messages):
            return messages
        out: list[Any] = []
        pending: list[Image] = []
        for message in messages:
            if pending and getattr(message, "role", None) != "tool":
                out.append(Message(role="user", content=cls.FOLLOW_UP, images=pending))
                pending = []
            if cls._carries_images(message):
                if vision:
                    pending.extend(message.images)
                message = message.model_copy(update={"images": None})
            out.append(message)
        if pending:
            out.append(Message(role="user", content=cls.FOLLOW_UP, images=pending))
        return out

    @staticmethod
    def _with_messages(
        args: tuple[Any, ...], kwargs: dict[str, Any], change: Any
    ) -> tuple[tuple[Any, ...], dict[str, Any]]:
        """``(args, kwargs)`` with ``messages``, from the keywords or ``args[0]``, passed through ``change``."""
        if "messages" in kwargs:
            changed = change(kwargs["messages"])
            if changed is kwargs["messages"]:
                return args, kwargs
            return args, {**kwargs, "messages": changed}
        if args:
            changed = change(args[0])
            if changed is not args[0]:
                return (changed, *args[1:]), kwargs
        return args, kwargs

    @staticmethod
    def _carries_images(message: Any) -> bool:
        return isinstance(message, Message) and message.role == "tool" and bool(message.images)

    @classmethod
    def _as_blocks(cls, message: Message) -> Message:
        """A copy of the tool message whose result is its text and then its images."""
        content = message.content
        blocks: list[dict[str, Any]] = []
        if isinstance(content, list):
            blocks.extend(content)
        elif content:
            blocks.append({"type": "text", "text": str(content)})
        blocks.extend(block for image in message.images or [] if (block := cls._block(image)))
        return message.model_copy(update={"content": blocks, "images": None})

    @classmethod
    def _block(cls, image: Image) -> dict[str, Any] | None:
        """The Messages API image block for ``image``, or ``None`` when it holds no bytes of a type the API takes."""
        data = image.content
        if data is None and image.filepath is not None:
            data = Path(image.filepath).read_bytes()
        mime = image.mime_type or (f"image/{image.format}" if image.format else None)
        mime = "image/jpeg" if mime == "image/jpg" else mime
        if not isinstance(data, bytes) or mime not in cls._ANTHROPIC_TYPES:
            return None
        return {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": mime,
                "data": base64.b64encode(data).decode(),
            },
        }


__all__ = ["ToolResultImages"]
