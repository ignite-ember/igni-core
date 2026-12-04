"""The output limit igni falls back on where an API requires one and nothing names it."""

from __future__ import annotations

from typing import Final

ANTHROPIC_FALLBACK_MAX_TOKENS: Final = 8192
"""``max_tokens`` for a Messages API model whose entry and igni server name none: the API requires one.

Conservative on purpose, the same as Agno's own default: every Claude model
writes at least this much. The connection (or the entry) should set the real one.
"""
