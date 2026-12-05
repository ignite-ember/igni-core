"""Where a Messages request asks Claude's prompt cache to read and write.

Claude's cache is a prefix match up to each ``cache_control`` breakpoint,
in the order ``tools``, ``system``, ``messages``. Agno marks the system
prompt and the last tool, which caches only the part that never grows.
In a coding turn the conversation is most of the prompt, and it grows by
a tool call and its result every step, so this marks it too:

* the last block of the last message, where this request writes the
  conversation so far; and
* the last block of the message that ended the request before, where
  that request wrote it, so this one reads it back even when the turn
  added more than the twenty blocks a breakpoint looks back over.

Anthropic allows four breakpoints in all; the messages get what the
system prompt and the tools leave, at most two. A request whose messages
already carry a breakpoint is left as its caller wrote it. Blocks are
copied, never changed in place: the message lists can share them with the
session's history. ``cache_control`` is read by the API, not the model, so
no text the model reads changes.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any, ClassVar, Literal

PromptCacheTtl = Literal["5m", "1h"]


class PromptCacheBreakpoints:
    """Puts rolling ``cache_control`` breakpoints on a Messages request's conversation."""

    MAX_BREAKPOINTS: ClassVar[int] = 4
    """Anthropic's limit on breakpoints in one request."""
    MESSAGE_BREAKPOINTS: ClassVar[int] = 2
    """The most this puts on the messages: the new end and the previous one."""
    CACHEABLE: ClassVar[frozenset[str]] = frozenset(
        {"text", "image", "document", "search_result", "tool_use", "tool_result"}
    )
    """Block types that take ``cache_control``; thinking blocks do not."""

    def __init__(self, ttl: PromptCacheTtl = "5m") -> None:
        self.ttl: PromptCacheTtl = ttl

    def control(self, ttl: PromptCacheTtl | None = None) -> dict[str, str]:
        """The ``cache_control`` object for *ttl*, this one's when not given."""
        if (ttl or self.ttl) == "1h":
            return {"type": "ephemeral", "ttl": "1h"}
        return {"type": "ephemeral"}

    def place(
        self,
        messages: Sequence[Any],
        *,
        system: Any = None,
        tools: Any = None,
    ) -> list[Any]:
        """*messages* with breakpoints on the new end and the previous one, in a new list."""
        marked = list(messages)
        if not marked or any(self._marks_of(message) for message in marked):
            return marked
        earlier = [*self._marks_in(tools), *self._marks_in(system)]
        room = min(self.MESSAGE_BREAKPOINTS, self.MAX_BREAKPOINTS - len(earlier))
        if room <= 0:
            return marked
        # A 1h entry may not follow a 5m one: messages come after tools and system.
        ttl: PromptCacheTtl = (
            "5m" if any(self._ttl_of(mark) == "5m" for mark in earlier) else self.ttl
        )
        for index in self._targets(marked)[:room]:
            marked[index] = self._marked(marked[index], ttl)
        return marked

    # ── Which messages ────────────────────────────────────────────

    def _targets(self, messages: list[Any]) -> list[int]:
        """The last message that can carry a breakpoint, then the one that ended the request before."""
        found: list[int] = []
        last = self._last_markable(messages, len(messages))
        if last is None:
            return found
        found.append(last)
        previous = self._previous_end(messages, last)
        if previous is not None:
            found.append(previous)
        return found

    def _previous_end(self, messages: list[Any], last: int) -> int | None:
        """The user message before the latest reply: where the request before ended."""
        reply = next(
            (i for i in range(last, -1, -1) if self._role(messages[i]) == "assistant"),
            None,
        )
        if reply is None:
            return None
        before = next(
            (i for i in range(reply - 1, -1, -1) if self._role(messages[i]) == "user"), None
        )
        if before is None:
            return None
        return self._last_markable(messages, before + 1)

    def _last_markable(self, messages: list[Any], end: int) -> int | None:
        """The last message before *end* with a block that takes ``cache_control``."""
        for index in range(end - 1, -1, -1):
            if self._markable_block(messages[index]) is not None:
                return index
        return None

    # ── Which block ───────────────────────────────────────────────

    def _markable_block(self, message: Any) -> int | None:
        """The index of the message's last block that takes ``cache_control``; -1 for string content."""
        content = self._content(message)
        if isinstance(content, str):
            return -1 if content.strip() else None
        if not isinstance(content, list):
            return None
        for index in range(len(content) - 1, -1, -1):
            block = content[index]
            kind = self._field(block, "type")
            if kind not in self.CACHEABLE:
                continue
            if kind == "text" and not str(self._field(block, "text") or "").strip():
                continue
            return index
        return None

    def _marked(self, message: Any, ttl: PromptCacheTtl) -> Any:
        """A copy of *message* with ``cache_control`` on its last cacheable block."""
        index = self._markable_block(message)
        content = self._content(message)
        if index is None:
            return message
        if index == -1:
            blocks: list[Any] = [{"type": "text", "text": content}]
            index = 0
        else:
            blocks = list(content)
        blocks[index] = {**self._as_dict(blocks[index]), "cache_control": self.control(ttl)}
        return {**self._as_dict(message), "content": blocks}

    # ── Reading blocks of any shape ───────────────────────────────

    @staticmethod
    def _as_dict(value: Any) -> dict[str, Any]:
        """A dict as the SDK would send *value*: a pydantic block dumped the SDK's way."""
        if isinstance(value, Mapping):
            return dict(value)
        dump = getattr(value, "model_dump", None)
        if callable(dump):
            dumped: dict[str, Any] = dump(
                exclude_unset=True,
                mode="json",
                by_alias=True,
                exclude=getattr(value, "__api_exclude__", None),
            )
            return dumped
        raise TypeError(f"Cannot mark a block of type {type(value).__name__}")

    @staticmethod
    def _field(value: Any, name: str) -> Any:
        if isinstance(value, Mapping):
            return value.get(name)
        return getattr(value, name, None)

    def _role(self, message: Any) -> Any:
        return self._field(message, "role")

    def _content(self, message: Any) -> Any:
        return self._field(message, "content")

    def _marks_of(self, message: Any) -> list[Any]:
        content = self._content(message)
        return self._marks_in(content) if isinstance(content, list) else []

    def _marks_in(self, blocks: Any) -> list[Any]:
        """The ``cache_control`` objects on *blocks* (a list of blocks or tools, or a string)."""
        if not isinstance(blocks, Iterable) or isinstance(blocks, (str, bytes, Mapping)):
            return []
        return [
            mark for block in blocks if (mark := self._field(block, "cache_control")) is not None
        ]

    def _ttl_of(self, mark: Any) -> PromptCacheTtl:
        return "1h" if self._field(mark, "ttl") == "1h" else "5m"
