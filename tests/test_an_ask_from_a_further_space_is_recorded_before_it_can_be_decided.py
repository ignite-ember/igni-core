"""An ask raised in a person's further space is recorded with igni server before it can be decided (SRV-6).

DocChain's decisions name the ask and its person, not where it was raised, so
igni server wakes the person's desktop or default VM unless the space told it
the ask is the space's. igni in a further space records each ask's slug
(``PUT /v1/me/docchain-asks/{slug}``, the space's own session) after DocChain
names the document and before its first version is written: nobody can
decide on a document with no version. Elsewhere nothing is recorded.

DocChain and igni server are HTTP fakes behind the real clients.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from igni_core.backend.docchain_approvals import DocChainApprovals
from igni_core.core.approvals.docchain.ask_spaces import (
    AskNotRecorded,
    IgniServerAskSpaces,
)
from igni_core.core.approvals.docchain.client import DocChainClient
from igni_core.core.approvals.docchain.intake import DecisionIntake
from igni_core.core.approvals.docchain.publisher import DocChainPublisher
from igni_core.core.db.database import Database
from igni_core.core.sandbox_approvals.in_effect import ApprovalsInEffect
from igni_core.core.sandbox_approvals.schemas import ApprovalsPolicy
from igni_core.extensions.service_token import IgniSession
from igni_core.notifications.server_client import SignedInServer
from tests.test_an_ask_is_decided_in_docchain import (
    AGENT_TOKEN,
    PERSON,
    PROJECT,
    Clock,
    FakeDocChain,
    Settled,
    _asked,
)

SPACE = "sp-release"
ORG = "o-acme"


class IgniServer:
    """``PUT /v1/me/docchain-asks/{slug}``: who recorded what, and what DocChain held by then."""

    def __init__(self, docchain: FakeDocChain) -> None:
        self.docchain = docchain
        self.status = 204
        self.down = False
        self.recorded: list[tuple[str, str]] = []
        #: For each recording: the versions DocChain held of that document when it came.
        self.versions_then: list[list[int]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("igni server is down")
        assert request.method == "PUT"
        assert request.url.path.startswith("/v1/me/docchain-asks/")
        slug = request.url.path.rsplit("/", 1)[1]
        self.recorded.append((slug, request.headers.get("authorization", "")))
        self.versions_then.append(list(self.docchain.docs.get(slug, {}).get("versions", {})))
        return httpx.Response(self.status)


def _spaces(server: IgniServer, space: str | None = SPACE) -> IgniServerAskSpaces:
    signed_in = SignedInServer(
        api_url=lambda: "https://igni.test",
        session=lambda: IgniSession(access_token="space-session", org_id=ORG),
    )
    return IgniServerAskSpaces(
        signed_in, lambda: space, transport=httpx.MockTransport(server.handler)
    )


@pytest.fixture
def docchain() -> FakeDocChain:
    return FakeDocChain()


@pytest.fixture
def server(docchain: FakeDocChain) -> IgniServer:
    return IgniServer(docchain)


@pytest.fixture
def clock() -> Clock:
    return Clock()


def _approvals(
    tmp_path: Path, docchain: FakeDocChain, clock: Clock, spaces: IgniServerAskSpaces | None
) -> DocChainApprovals:
    async def access() -> tuple[str, str]:
        return "https://docchain.test", AGENT_TOKEN

    built = DocChainApprovals(
        db=Database(tmp_path / "state.db"),
        access=access,
        orchestrator=None,
        person=lambda: PERSON,
        ask_spaces=spaces,
        clock=clock,
    )
    built.client = DocChainClient(access, transport=httpx.MockTransport(docchain.handler))
    built.publisher = DocChainPublisher(built.store, built.client, spaces)
    built.intake = DecisionIntake(built.store, built.client, Settled(), clock=clock)
    return built


@pytest.fixture(autouse=True)
def _project():
    ApprovalsInEffect.publish(ApprovalsPolicy(docchain_project=PROJECT), None)
    yield
    ApprovalsInEffect.publish(None, None)


async def test_a_further_spaces_ask_is_recorded_before_its_first_version(
    tmp_path, docchain, server, clock
):
    approvals = _approvals(tmp_path, docchain, clock, _spaces(server))

    assert await approvals.asked("chat-1", "req-1", _asked())
    assert await approvals.publisher.publish_due() == 1

    assert server.recorded == [("s-req-1", "Bearer space-session")]
    assert server.versions_then == [[]], "recorded before anyone could decide on it"
    assert list(docchain.docs["s-req-1"]["versions"]) == [1]
    ask = approvals.store.get("req-1")
    assert ask is not None and ask.slug == "s-req-1"


async def test_outside_a_further_space_nothing_is_recorded(tmp_path, docchain, server, clock):
    approvals = _approvals(tmp_path, docchain, clock, _spaces(server, space=None))

    assert await approvals.asked("chat-1", "req-1", _asked())
    assert await approvals.publisher.publish_due() == 1

    assert server.recorded == []
    assert list(docchain.docs["s-req-1"]["versions"]) == [1]


async def test_without_a_recorder_the_ask_is_published_as_before(tmp_path, docchain, clock):
    approvals = _approvals(tmp_path, docchain, clock, None)

    assert await approvals.asked("chat-1", "req-1", _asked())

    assert await approvals.publisher.publish_due() == 1


@pytest.mark.parametrize("trouble", ["down", 500, 401])
async def test_igni_server_not_told_now_holds_the_ask_back_and_it_goes_later(
    tmp_path, docchain, server, clock, trouble
):
    approvals = _approvals(tmp_path, docchain, clock, _spaces(server))
    if trouble == "down":
        server.down = True
    else:
        server.status = trouble
    assert await approvals.asked("chat-1", "req-1", _asked())

    assert await approvals.publisher.publish_due() == 0
    assert docchain.docs["s-req-1"]["versions"] == {}, "no version, so nothing to decide yet"
    server.down, server.status = False, 204
    clock.now += 15
    assert await approvals.publisher.publish_due() == 1

    assert server.recorded[-1] == ("s-req-1", "Bearer space-session")
    assert list(docchain.docs["s-req-1"]["versions"]) == [1]


@pytest.mark.parametrize("status", [403, 404, 409])
async def test_igni_server_not_taking_it_lets_the_ask_go(
    tmp_path, docchain, server, clock, status, caplog
):
    """An older igni server, or one that answers so for good: a decision then wakes the person."""
    approvals = _approvals(tmp_path, docchain, clock, _spaces(server))
    server.status = status
    assert await approvals.asked("chat-1", "req-1", _asked())

    assert await approvals.publisher.publish_due() == 1

    assert list(docchain.docs["s-req-1"]["versions"]) == [1]
    assert "s-req-1" in caplog.text


async def test_a_retried_publish_records_again(tmp_path, docchain, server, clock):
    """Lost after the record and before the version: the next attempt records again, a no-op on igni server."""
    approvals = _approvals(tmp_path, docchain, clock, _spaces(server))
    docchain.lose_next_answer = True
    assert await approvals.asked("chat-1", "req-1", _asked())

    assert await approvals.publisher.publish_due() == 0
    clock.now += 15
    assert await approvals.publisher.publish_due() == 1

    assert [slug for slug, _ in server.recorded] == ["s-req-1", "s-req-1"]
    assert list(docchain.docs["s-req-1"]["versions"]) == [1]


async def test_signed_out_is_not_told_now():
    signed_out = SignedInServer(api_url=lambda: "https://igni.test", session=lambda: None)

    with pytest.raises(AskNotRecorded):
        await IgniServerAskSpaces(signed_out, lambda: SPACE).record("s-req-1")
