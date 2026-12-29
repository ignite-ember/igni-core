"""The sub-agent calls a person allowed when Bypass mode's last check asked, waiting for their audit entry."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any


class GuardAllowedCalls:
    """Calls the check put to a person, who allowed them, taken once by the hook that audits the run.

    A sub-agent's call is checked by its
    :class:`~igni_core.core.hooks.subagent_tool_hook.SubAgentToolHook` and
    audited by the :class:`~igni_core.core.hooks.tool_audit_hook.ToolAuditHook`
    it wraps, which sees only that the call runs: without this, a call the
    person allowed reads as Bypass mode's (``mode``) or the policy's.
    """

    def __init__(self) -> None:
        self._calls: dict[str, int] = {}

    @staticmethod
    def _key(tool: str, args: Mapping[str, Any] | None) -> str:
        """One key per tool and argument values."""
        return json.dumps([tool, dict(args or {})], sort_keys=True, default=str)

    def record(self, tool: str, args: Mapping[str, Any] | None) -> None:
        """A person allowed this call when the check asked about it."""
        key = self._key(tool, args)
        self._calls[key] = self._calls.get(key, 0) + 1

    def take(self, tool: str, args: Mapping[str, Any] | None) -> bool:
        """Whether a person allowed this call when asked, once."""
        key = self._key(tool, args)
        waiting = self._calls.pop(key, 0)
        if waiting > 1:
            self._calls[key] = waiting - 1
        return waiting > 0


__all__ = ["GuardAllowedCalls"]
