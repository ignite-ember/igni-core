"""In a person's further space, igni says which space it is (CORE-10).

igni server's ``service-identity.md`` §17.7: a person's further space's VM
holds the person's own session, which carries ``space`` (the space's id)
and ``space_name`` (its name when issued). igni is signed in as the person
there, so their account shows as on their own VM; the status line also
names the space, and an ask it publishes to DocChain names both the
person (``started_by``) and the space, so whoever decides it on a phone
knows where the call would run.
"""

from __future__ import annotations

import base64
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from igni_core.backend.account_backend import AccountStatus
from igni_core.backend.docchain_approvals import DocChainApprovals, signed_in_space
from igni_core.core.approvals.docchain.client import DocChainClient
from igni_core.core.approvals.docchain.publisher import DocChainPublisher
from igni_core.core.auth.credentials import CloudCredentials
from igni_core.core.db.database import Database
from igni_core.core.sandbox_approvals.in_effect import ApprovalsInEffect
from igni_core.core.sandbox_approvals.schemas import ApprovalsPolicy
from igni_core.core.session.cloud_auth import SessionCloudAuth
from igni_core.extensions.principal import PrincipalKind, SignedInPerson
from igni_core.extensions.store import ExtensionStore
from tests.test_an_ask_is_decided_in_docchain import AGENT_TOKEN, FakeDocChain, _asked

PERSON = "u-ada"
PROJECT = "p-asks"


def _jwt(claims: dict[str, Any]) -> str:
    def part(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    return f"{part(b'{}')}.{part(json.dumps(claims).encode())}.sig"


def _signed_in(path: Path, **claims: Any) -> str:
    """Ada's session saved where igni reads it; ``claims`` adds to it."""
    token = _jwt({"sub": PERSON, "kind": "person", "org": "o", "org_name": "Acme", **claims})
    expires = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    path.write_text(
        json.dumps({"access_token": token, "email": "ada@acme.test", "expires_at": expires})
    )
    return str(path)


# ── The session names the space ───────────────────────────────────


def test_a_session_for_a_space_names_it(tmp_path: Path):
    creds = CloudCredentials(
        _signed_in(tmp_path / "c.json", space="sp-2", space_name="Research", inc="sp-2")
    )
    assert (creds.user_id, creds.kind) == (PERSON, "person"), "it is the person's session"
    assert (creds.space, creds.space_name) == ("sp-2", "Research")


def test_a_persons_own_session_names_no_space(tmp_path: Path):
    creds = CloudCredentials(_signed_in(tmp_path / "c.json"))
    assert (creds.space, creds.space_name) == (None, None)


def test_a_name_without_a_space_is_no_space(tmp_path: Path):
    creds = CloudCredentials(_signed_in(tmp_path / "c.json", space_name="Research"))
    assert creds.space_name is None


def test_in_a_space_extensions_are_called_for_the_person_in_their_group(tmp_path: Path):
    """The person's MCP approvals and extensions are theirs there, as on their own VM."""
    path = _signed_in(tmp_path / "c.json", space="sp-2", space_name="Research", group="eng")
    principal = SignedInPerson(path, ExtensionStore(tmp_path / "store"))()
    assert principal is not None
    assert (principal.kind, principal.id, principal.group) == (PrincipalKind.PERSON, PERSON, "eng")


def test_nobody_signed_in_is_in_no_space(tmp_path: Path):
    path = str(tmp_path / "none.json")
    assert CloudCredentials(path).space_name is None
    assert signed_in_space(path)() is None


# ── The status line ───────────────────────────────────────────────


class _NoPack:
    def load(self) -> None:
        return None


def _status(credentials_file: str) -> Any:
    cloud_auth = SessionCloudAuth(
        creds=CloudCredentials(credentials_file),
        server_url="https://igni.test",
        rebuild_team=lambda: None,
        catalog=None,  # type: ignore[arg-type] — no models are read for a status
    )
    return AccountStatus(SimpleNamespace(cloud_auth=cloud_auth), _NoPack())()  # type: ignore[arg-type]


def test_the_status_names_the_space_and_the_person(tmp_path: Path):
    status = _status(_signed_in(tmp_path / "c.json", space="sp-2", space_name="Research"))
    assert status.cloud_space == "Research"
    assert (status.cloud_email, status.cloud_org) == ("ada@acme.test", "Acme")


def test_on_the_persons_own_vm_or_desktop_the_status_names_no_space(tmp_path: Path):
    assert _status(_signed_in(tmp_path / "c.json")).cloud_space == ""


# ── An ask names the person and the space ─────────────────────────


@pytest.fixture
def docchain() -> FakeDocChain:
    return FakeDocChain()


@pytest.fixture
def published(tmp_path: Path, docchain: FakeDocChain):
    """Publish one ask from an igni signed in as Ada, in the space ``space`` names."""

    async def access() -> tuple[str, str]:
        return "https://docchain.test", AGENT_TOKEN

    async def publish(space: str | None) -> dict[str, Any]:
        approvals = DocChainApprovals(
            db=Database(tmp_path / f"state-{space}.db"),
            access=access,
            orchestrator=None,
            person=lambda: PERSON,
            space=lambda: space,
        )
        approvals.client = DocChainClient(access, transport=httpx.MockTransport(docchain.handler))
        approvals.publisher = DocChainPublisher(approvals.store, approvals.client)
        assert await approvals.asked("chat-1", "req-1", _asked())
        assert await approvals.publisher.publish_due() == 1
        [doc] = docchain.docs.values()
        docchain.docs.clear()
        return doc

    ApprovalsInEffect.publish(ApprovalsPolicy(docchain_project=PROJECT), None)
    yield publish
    ApprovalsInEffect.publish(None, None)


async def test_an_ask_from_a_space_names_the_person_and_the_space(published):
    doc = await published("Research")
    fields = doc["versions"][1]["metadata"]
    assert fields["started_by"] == PERSON
    assert fields["summary"] == "In Research: Push main to origin"
    assert doc["title"] == "git_push: In Research: Push main to origin"


async def test_an_ask_from_anywhere_else_reads_as_before(published):
    doc = await published(None)
    assert doc["versions"][1]["metadata"]["summary"] == "Push main to origin"
    assert doc["title"] == "git_push: Push main to origin"


def test_the_backend_reads_the_space_from_the_saved_session(tmp_path: Path):
    path = _signed_in(tmp_path / "c.json", space="sp-2", space_name="Research")
    assert signed_in_space(path)() == "Research"
