"""A turn that arrives while igni server's model list is still loading waits for it, bounded."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable

from igni_core.core.config.settings import Settings
from igni_core.core.layer import layers

logger = logging.getLogger(__name__)


class ModelListWait:
    """Holds a turn until the session has a model, where the models come only from igni server.

    It asks igni server itself as it waits (``fetch``): a session made
    before the VM's token was usable missed the sign-in that would have
    brought them, and nothing else asks again for it.
    """

    #: The longest a turn waits for the list before it runs without one.
    LIMIT_S = 15.0
    #: How often the session's registry is looked at while it waits.
    POLL_S = 0.25
    #: Between asks of igni server while the list has not come.
    FETCH_EVERY_S = 2.0

    def __init__(
        self,
        settings: Callable[[], Settings],
        fetch: Callable[[], Awaitable[object]] | None = None,
    ) -> None:
        self._settings = settings
        self._fetch = fetch

    async def until_loaded(self) -> bool:
        """False only when a model on its way did not come in time; the desktop never waits."""
        if not layers.current().waits_for_server_models():
            return True
        if self._loaded():
            return True
        started = time.monotonic()
        deadline = started + self.LIMIT_S
        next_fetch = started
        fetch = self._fetch
        while time.monotonic() < deadline:
            if fetch is not None and time.monotonic() >= next_fetch:
                await self._ask(fetch)
                next_fetch = time.monotonic() + self.FETCH_EVERY_S
            else:
                await asyncio.sleep(self.POLL_S)
            if self._loaded():
                logger.info(
                    "the turn waited %.1fs for igni server's model list", time.monotonic() - started
                )
                return True
        logger.warning(
            "no model from igni server after %.0fs; the turn runs without one", self.LIMIT_S
        )
        return False

    @staticmethod
    async def _ask(fetch: Callable[[], Awaitable[object]]) -> None:
        """Ask igni server once; a failure is the next ask's to retry."""
        try:
            await fetch()
        except Exception as exc:  # noqa: BLE001 — the wait outlives a failed ask
            logger.debug("igni server's model list could not be fetched: %s", exc)

    def _loaded(self) -> bool:
        return bool(self._settings().models.registry)


__all__ = ["ModelListWait"]
