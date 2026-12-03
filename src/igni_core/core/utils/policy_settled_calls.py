"""The paused calls the permission policy confirmed, waiting for their audit entry."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from igni_core.core.utils.audit_schemas import SettledCall


class PolicySettledCalls:
    """Paused calls confirmed by the policy, taken once by the hook that audits the run."""

    def __init__(self) -> None:
        self._calls: dict[str, list[SettledCall]] = {}

    @staticmethod
    def _key(tool: str, args: Mapping[str, Any] | None) -> str:
        """One key per tool and argument values."""
        return json.dumps([tool, dict(args or {})], sort_keys=True, default=str)

    def record(self, tool: str, args: Mapping[str, Any] | None, call: SettledCall) -> None:
        """The policy confirmed this paused call."""
        self._calls.setdefault(self._key(tool, args), []).append(call)

    def take(self, tool: str, args: Mapping[str, Any] | None) -> SettledCall | None:
        """The policy's confirmation of this call, once; ``None`` when a person confirmed it."""
        key = self._key(tool, args)
        waiting = self._calls.get(key)
        if not waiting:
            return None
        call = waiting.pop(0)
        if not waiting:
            del self._calls[key]
        return call


__all__ = ["PolicySettledCalls"]
