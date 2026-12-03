"""What the decisions service last said it cannot do, kept until it is worth asking again."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable

from igni_core.core.decisions.schemas import DecisionsUnavailable


class KnownUnavailable:
    """The last refusal that will not change soon, and when to ask again."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._refusal: DecisionsUnavailable | None = None
        self._until = 0.0

    def remember(self, refusal: DecisionsUnavailable, seconds: float) -> None:
        """Answer with ``refusal`` for the next ``seconds`` instead of asking."""
        with self._lock:
            self._refusal = refusal
            self._until = self._clock() + seconds

    def forget(self) -> None:
        """The service answered: ask it from now on."""
        with self._lock:
            self._refusal = None

    def check(self) -> None:
        """Raise the remembered refusal while it holds."""
        with self._lock:
            refusal = self._refusal
            if refusal is None:
                return
            if self._clock() >= self._until:
                self._refusal = None
                return
        raise DecisionsUnavailable(str(refusal))


__all__ = ["KnownUnavailable"]
