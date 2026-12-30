"""DocChain's client API, as igni's asks need it.

Every call goes as whoever this igni acts as, with a token igni server
issued for DocChain's URL (``docs/service-identity.md`` §9), marked
``X-DocChain-Actor: agent``: DocChain then holds a result to its ask's
decisions (the stop on red). An app writing names the person it acts for
(``X-DocChain-Acting-For``). So does a person's own igni: it writes as the
person's agent, an app's kind of token for ``agent-<user id>`` (§9.3), so
DocChain records the agent as the writer and the person may decide on what
it asked. With a person's own token (an igni server without agents) it
names nobody, since DocChain refuses the header from anyone but an app.

A publish is safe to repeat: the document's ``doc_id`` is the ask's id, so
publishing again changes nothing, and a first version already written is
found and taken as it is when its content is what igni would write.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from html import escape
from typing import Any

import httpx
from pydantic import BaseModel

from igni_core.core.activity.http import BusyAsyncClient
from igni_core.core.approvals.docchain.documents import (
    ACTION_TYPE,
    RESULT_TYPE,
    AskDocument,
    ResultDocument,
)
from igni_core.core.auth.schemas import JwtClaims

#: ``(DocChain's URL, a bearer token for it)``; raises when there is none.
DocChainAccess = Callable[[], Awaitable[tuple[str, str]]]

TIMEOUT_SECONDS = 15.0


def _writes_as_an_app(token: str) -> bool:
    """Whether ``token`` is an app's (``kind: app``), the one caller DocChain lets name whom it acts for.

    Read without checking the signature: DocChain checks the token, and this
    only decides whether to send a header it would refuse from anyone else.
    """
    claims = JwtClaims.decode(token)
    return claims is not None and claims.kind == "app"


class DocChainUnavailable(Exception):
    """DocChain could not be reached, or answered as a server that cannot now: try again later."""


class DocChainRefused(Exception):
    """DocChain answered, and said no: trying again sends the same thing."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"{status}: {detail}")
        self.status = status
        self.detail = detail


class Published(BaseModel):
    slug: str
    n: int


class DocChainClient:
    def __init__(
        self, access: DocChainAccess, *, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self._access = access
        self._transport = transport

    async def publish_ask(
        self, ask: AskDocument, *, started: Callable[[str], Awaitable[None]] | None = None
    ) -> Published:
        """The ask's document, then its first version; ``started(slug)`` runs between the two.

        Nobody can decide on the ask before its first version is written, so
        what ``started`` does is done before any decision (a further space
        records the ask with igni server, ``ask_spaces.py``). What it raises
        fails the publish, which is tried again as a whole.
        """
        slug = await self._start(
            ask.binding.requirement_id,
            ask.title,
            ask.project_id,
            ACTION_TYPE,
            policy=ask.policy(),
            acting_for=ask.started_by,
        )
        if started is not None:
            await started(slug)
        content = ask.binding.content()
        await self._first_version(
            slug, content, {"metadata": ask.fields}, acting_for=ask.started_by
        )
        return Published(slug=slug, n=1)

    async def publish_result(self, result: ResultDocument, *, acting_for: str) -> Published:
        slug = await self._start(
            result.doc_id,
            f"{result.tool}: {result.outcome}",
            result.project_id,
            RESULT_TYPE,
            acting_for=acting_for,
        )
        body = {
            "metadata": result.fields(),
            "sources": {
                "pins": [{"doc_id": result.ask_doc_id, "n": result.ask_n, "state": "confirmed"}]
            },
        }
        await self._first_version(slug, result.content(), body, acting_for=acting_for)
        return Published(slug=slug, n=1)

    async def decisions(self, slug: str) -> dict[str, Any]:
        return await self._json("GET", f"/v1/docchain/shared/{slug}/decisions")

    async def version(self, slug: str, n: int) -> dict[str, Any]:
        return await self._json("GET", f"/v1/docchain/shared/{slug}/versions/{n}")

    async def chain(self, slug: str) -> dict[str, Any]:
        """The document's chain, checked by DocChain: ``ok``, ``head_n`` and the head's ``head_hash``."""
        return await self._json("GET", f"/v1/docchain/shared/{slug}/chain")

    async def _start(
        self,
        doc_id: str,
        title: str,
        project_id: str,
        type_name: str,
        *,
        policy: dict[str, Any] | None = None,
        acting_for: str,
    ) -> str:
        body: dict[str, Any] = {
            "doc_id": doc_id,
            "title": title,
            "version": 1,
            "html": f"<p>{escape(title)}</p>",
            "visibility": "private",
            "audience": [],
            "project_id": project_id,
            "type": type_name,
        }
        if policy is not None:
            body["approval_policy"] = policy
        started = await self._json("POST", "/v1/docchain/shared", json=body, acting_for=acting_for)
        return str(started["slug"])

    async def _first_version(
        self, slug: str, content: str, extra: dict[str, Any], *, acting_for: str
    ) -> None:
        try:
            await self._json(
                "POST",
                f"/v1/docchain/shared/{slug}/versions",
                json={"content": content, "base_n": 0, **extra},
                acting_for=acting_for,
            )
        except DocChainRefused as refused:
            if refused.status != 409:
                raise
            # Written before, by an attempt whose answer was lost: the same
            # content is the same version. Anything else is a real refusal.
            try:
                written = await self.version(slug, 1)
            except DocChainRefused:
                raise refused from None
            if written.get("content") != content:
                raise

    async def _json(
        self, method: str, path: str, *, json: dict[str, Any] | None = None, acting_for: str = ""
    ) -> dict[str, Any]:
        try:
            url, token = await self._access()
        except Exception as exc:  # noqa: BLE001 — no token now is DocChain unavailable now
            raise DocChainUnavailable(f"no token for DocChain: {exc}") from exc
        headers = {"Authorization": f"Bearer {token}", "X-DocChain-Actor": "agent"}
        if acting_for and _writes_as_an_app(token):
            headers["X-DocChain-Acting-For"] = acting_for
        try:
            async with BusyAsyncClient(
                base_url=url.rstrip("/"),
                timeout=TIMEOUT_SECONDS,
                transport=self._transport,
                busy_holder="docchain-approvals",
            ) as http:
                answer = await http.request(method, path, json=json, headers=headers)
        except httpx.HTTPError as exc:
            raise DocChainUnavailable(str(exc)) from exc
        if answer.status_code >= 500 or answer.status_code in (401, 408, 429):
            raise DocChainUnavailable(f"{answer.status_code}")
        if answer.status_code >= 400:
            raise DocChainRefused(answer.status_code, answer.text[:500])
        return dict(answer.json())
