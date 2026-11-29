"""Whether the model is calling the same tool with the same arguments again."""

from __future__ import annotations

import json
from collections import deque
from collections.abc import Mapping
from typing import Any


class LoopDetector:
    """Whether a call repeats one of the recent ones.

    A repeat is the same tool with the same arguments. Grepping two
    different files is two different calls and a model that reads two
    files is not looping; only an identical pair counts.
    """

    #: How many recent calls are remembered.
    WINDOW = 5

    def __init__(self, window: int = WINDOW) -> None:
        self._window = max(1, window)
        self._seen: deque[tuple[str, str]] = deque(maxlen=self._window)

    def repeat(self, tool: str, args: Mapping[str, Any]) -> bool:
        """Whether this call repeats a recent one; records the call either way."""
        key = (tool, self._canonical(args))
        repeated = key in self._seen
        self._seen.append(key)
        return repeated

    @staticmethod
    def _canonical(args: Mapping[str, Any]) -> str:
        """The arguments as one string two calls can be compared by."""
        return json.dumps(args, sort_keys=True, default=str)
