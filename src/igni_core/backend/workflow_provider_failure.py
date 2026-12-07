"""The provider's own reason out of a workflow agent call whose run failed.

A non-streamed Agno run does not raise when the provider refuses the call: it
comes back with ``status=error`` and the error's text as its content, which
for an Anthropic or OpenAI SDK error reads ``Error code: 400 - {...}``.
"""

from __future__ import annotations

import ast
import json
import re
from typing import Any


class ProviderFailure:
    """A failed run's status code, when it gave one, and the provider's message."""

    #: The SDKs' wording of a provider's error status and body.
    _SDK_ERROR = re.compile(r"^Error code: (?P<status>\d{3})(?: - (?P<body>.*))?$", re.DOTALL)
    #: Words that place a provider's 400 on the response format rather than the prompt.
    _SCHEMA_WORDS = ("schema", "output_config", "response_format", "additionalproperties")

    def __init__(self, message: str, status_code: int | None = None) -> None:
        self.message = message
        self.status_code = status_code

    @classmethod
    def of(cls, content: str) -> ProviderFailure:
        """The failure a failed run's content describes."""
        text = content.strip()
        found = cls._SDK_ERROR.match(text)
        if found is None:
            return cls(text or "the model call failed")
        status_code = int(found.group("status"))
        message = cls._message_in(found.group("body") or "")
        return cls(message or text, status_code)

    @property
    def about_schema(self) -> bool:
        """Whether the provider refused the call's response format."""
        lowered = self.message.lower()
        return self.status_code == 400 and any(word in lowered for word in self._SCHEMA_WORDS)

    def refusal(self, *, with_schema: bool) -> str:
        """What the workflow script is told."""
        if with_schema and self.about_schema:
            return f"schema refused by the provider: {self.message}"
        return f"agent call failed: {self.message}"

    @staticmethod
    def _message_in(body: str) -> str:
        """The ``error.message`` of an error body the SDK printed as JSON or as a Python dict."""
        parsed: Any = None
        for read in (json.loads, ast.literal_eval):
            try:
                parsed = read(body)
                break
            except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
                continue
        if not isinstance(parsed, dict):
            return body.strip()
        error = parsed.get("error")
        fields = error if isinstance(error, dict) else parsed
        message = fields.get("message")
        if isinstance(message, str) and message.strip():
            return message.strip()
        if isinstance(error, str) and error.strip():
            return error.strip()
        return body.strip()


__all__ = ["ProviderFailure"]
