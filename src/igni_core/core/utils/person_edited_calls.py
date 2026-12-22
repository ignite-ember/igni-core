"""The paused calls a person edited before approving, waiting for their audit entry."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from igni_core.core.utils.audit_schemas import EditedCall


class PersonEditedCalls:
    """Calls a person approved with edited arguments, taken once by the hook that audits the run."""

    def __init__(self) -> None:
        self._calls: dict[str, list[EditedCall]] = {}

    @staticmethod
    def _key(tool: str, args: Mapping[str, Any] | None) -> str:
        """One key per tool and argument values: the edited ones, as the call runs with them."""
        return json.dumps([tool, dict(args or {})], sort_keys=True, default=str)

    def record(
        self, tool: str, original: Mapping[str, Any] | None, edited: Mapping[str, Any]
    ) -> EditedCall:
        """The person approved ``tool`` with ``edited`` in place of ``original``."""
        before, after = dict(original or {}), dict(edited)
        changed = sorted(
            name for name in before.keys() | after.keys() if before.get(name) != after.get(name)
        )
        call = EditedCall(changed=changed)
        self._calls.setdefault(self._key(tool, after), []).append(call)
        return call

    def take(self, tool: str, args: Mapping[str, Any] | None) -> EditedCall | None:
        """The person's edit of this call, once; ``None`` when it runs as the model asked."""
        key = self._key(tool, args)
        waiting = self._calls.get(key)
        if not waiting:
            return None
        call = waiting.pop(0)
        if not waiting:
            del self._calls[key]
        return call


__all__ = ["PersonEditedCalls"]
