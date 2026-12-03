"""Each model family's maximum output tokens, used when an entry and igni server name none."""

from __future__ import annotations

from types import MappingProxyType
from typing import Final

FAMILY_MAX_OUTPUT_TOKENS: Final = MappingProxyType(
    {
        "claude-fable-": 128_000,
        "claude-mythos-": 128_000,
        "claude-opus-5": 128_000,
        "claude-opus-4-6": 128_000,
        "claude-opus-4-7": 128_000,
        "claude-opus-4-8": 128_000,
        "claude-sonnet-5": 128_000,
        "claude-sonnet-4-6": 128_000,
        "claude-opus-4-0": 32_000,
        "claude-opus-4-1": 32_000,
        "claude-opus-4-2025": 32_000,
        "claude-3-haiku": 4_096,
        "claude-3": 8_192,
        "claude-": 64_000,
        "gpt-5": 128_000,
    }
)
"""Model id prefix to the family's maximum output; the longest matching prefix wins (Anthropic and OpenAI model docs)."""

FAMILY_ANCHORS: Final = ("claude-", "gpt-5")
"""Where a family name starts inside a routed id such as ``us.anthropic.claude-...`` or ``openai/gpt-5``."""
