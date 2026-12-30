"""igni in a person's further space tells igni server which asks it raises, so their decisions wake it (SRV-6).

DocChain's watch event names an ask and its person, never where the ask was
raised. Without this, igni server would wake the person's desktop or default
VM for a decision on an ask from a further space, and the run waiting in the
space would hear of it only when a window attached (CORE-4). So, in a
further space, the publisher records each ask's slug with igni server
(``PUT /v1/me/docchain-asks/{slug}``, the space's own session) after
DocChain names the document and before its first version is written: before
anyone can decide on it. Outside a further space nothing is recorded, and
the person is woken, as before.

Recording again is a no-op on igni server, so a publish that is tried again
records again. igni server not reachable now, or not taking the session now,
fails the attempt, which is tried again with backoff. igni server answering
that it does not take this space's asks (an older one without the route, or
a session it does not take for a further space's) is logged and the ask goes
on: a decision then wakes the person, as before this existed.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Protocol

import httpx

from igni_core.core.activity.http import BusyAsyncClient
from igni_core.extensions.service_token import NotSignedIn
from igni_core.notifications.server_client import SignedInServer

logger = logging.getLogger(__name__)

ASK_SPACES_PATH = "/v1/me/docchain-asks/{slug}"


class AskNotRecorded(Exception):
    """igni server could not be told now: the publish is tried again later."""


class AskSpaces(Protocol):
    async def record(self, slug: str) -> None:
        """Tell igni server this igni's space raised the ask ``slug``; :class:`AskNotRecorded` to try later."""
        ...


class IgniServerAskSpaces:
    """:class:`AskSpaces` against igni server, as the signed-in space; nothing outside a further space."""

    def __init__(
        self,
        server: SignedInServer,
        space: Callable[[], str | None],
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 15.0,
    ) -> None:
        self._server = server
        self._space = space
        self._transport = transport
        self._timeout = timeout

    async def record(self, slug: str) -> None:
        if not self._space():
            return
        try:
            api_url, session = await self._server.signed_in()
        except NotSignedIn as exc:
            raise AskNotRecorded(str(exc)) from exc
        path = ASK_SPACES_PATH.format(slug=slug)
        try:
            async with BusyAsyncClient(
                timeout=self._timeout, transport=self._transport, busy_holder="igni-server"
            ) as client:
                response = await client.put(
                    f"{api_url}{path}",
                    headers={"Authorization": f"Bearer {session.access_token}"},
                )
        except httpx.HTTPError as exc:
            raise AskNotRecorded(f"igni server could not be reached: {exc}") from exc
        if response.status_code == 204:
            return
        if response.status_code == 409:
            logger.warning(
                "ask %s was recorded by another space first: a decision on it wakes that one", slug
            )
            return
        if response.status_code in (403, 404, 405, 422):
            logger.warning(
                "igni server does not take this space's ask %s (%s): a decision on it wakes the person",
                slug,
                response.status_code,
            )
            return
        raise AskNotRecorded(f"igni server answered {response.status_code} for {path}")


__all__ = ["ASK_SPACES_PATH", "AskNotRecorded", "AskSpaces", "IgniServerAskSpaces"]
