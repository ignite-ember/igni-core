"""Bypass's last check when Laya cannot judge: the rules alone decide, and the process says so once."""

from __future__ import annotations

import logging

from igni_core.core.decisions import DecisionsUnavailable
from igni_core.core.decisions.endpoints import URL_ENV
from igni_core.core.layer import layers

logger = logging.getLogger(__name__)


class RulesOnlyFallback:
    """Warns once per process that the safety model is out, why, and how to fix it."""

    def __init__(self) -> None:
        self._warned = False

    def note(self, exc: Exception) -> None:
        """Record that Laya could not judge a call; the first time, say why and what fixes it."""
        if self._warned:
            return
        self._warned = True
        logger.warning(self.notice(exc))

    @staticmethod
    def notice(exc: Exception) -> str:
        """The warning: the safety model is not available, why, and how to turn it back on."""
        why = str(exc) if isinstance(exc, DecisionsUnavailable) and str(exc) else type(exc).__name__
        layer = layers.current()
        if layer.decisions_endpoint() is not None:
            fix = (
                "Run the decisions service beside igni server (its DECISIONS_URL), or point "
                f"{URL_ENV} at a shared one, to turn it back on."
            )
        elif layer.starts_decisions_service():
            fix = "Install igni-core[decisions] to turn it back on."
        else:
            fix = f"Point {URL_ENV} at a shared decisions service to turn it back on."
        return (
            f"Bypass safety check: the safety model is not available ({why}), so only its rules "
            f"decide what to ask about. {fix}"
        )


#: The process's one fallback, shared by every session's guard, so the warning comes once.
process_fallback = RulesOnlyFallback()


__all__ = ["RulesOnlyFallback", "process_fallback"]
