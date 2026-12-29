"""From an ask's signing tier, igni checks the phone signature on DocChain's approval itself (CORE-11).

DocChain is the HTTP fake of ``test_an_ask_is_decided_in_docchain``, here also keeping the entries of its
decision log and its chain's head; the approver's phone is a P-256 key that signs ``igni.approval.v1``
payloads as igni mobile does. The approver's keys come from a stand-in of igni server's key set, or from
igni server's route behind the real reader.
"""

from __future__ import annotations

import base64
import hashlib
import json
from typing import Any

import httpx
import pytest
import rfc8785
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from igni_core.backend.docchain_approvals import DocChainApprovals
from igni_core.backend.schemas_pause import PendingRequirement
from igni_core.core.activity.registry import ActivityRegistry
from igni_core.core.approvals.docchain.client import DocChainClient
from igni_core.core.approvals.docchain.device_signatures import (
    DeviceKey,
    DeviceKeysUnavailable,
    IgniServerDeviceKeys,
    SignedApproval,
)
from igni_core.core.approvals.docchain.intake import DecisionIntake, DocChainDecisionEvents
from igni_core.core.approvals.docchain.publisher import DocChainPublisher
from igni_core.core.db.database import Database
from igni_core.core.sandbox_approvals.in_effect import ApprovalsInEffect
from igni_core.core.sandbox_approvals.schemas import ApprovalsPolicy
from igni_core.extensions.service_events import ServiceEvent
from igni_core.extensions.service_token import IgniSession
from igni_core.notifications.server_client import SignedInServer
from igni_core.protocol import messages as msg
from tests.test_an_ask_is_decided_in_docchain import (
    AGENT_TOKEN,
    CFO,
    PERSON,
    PROJECT,
    Clock,
    FakeDocChain,
    Settled,
)

ORG = "org-acme"
HEAD_HASH = "h" * 64
#: When DocChain recorded the approval; the clock's now is 2027-01-15T08:00:00Z.
RECORDED = "2027-01-15T08:00:00+00:00"


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


class Phone:
    """A phone's key in its Secure Enclave, and its public half as igni server lists it."""

    def __init__(self, role: str = "strong") -> None:
        self._key = ec.generate_private_key(ec.SECP256R1())
        numbers = self._key.public_key().public_numbers()
        self.x, self.y = _b64(numbers.x.to_bytes(32, "big")), _b64(numbers.y.to_bytes(32, "big"))
        jwk = {"crv": "P-256", "kty": "EC", "x": self.x, "y": self.y}
        self.kid = _b64(hashlib.sha256(rfc8785.dumps(jwk)).digest())  # RFC 7638
        self.role = role

    def listed(self) -> DeviceKey:
        return DeviceKey(kid=self.kid, role=self.role, x=self.x, y=self.y)  # type: ignore[arg-type]

    def jwk(self) -> dict[str, str]:
        return {
            "kid": self.kid,
            "role": self.role,
            "kty": "EC",
            "crv": "P-256",
            "x": self.x,
            "y": self.y,
        }

    def sign(self, signed: bytes) -> str:
        r, s = decode_dss_signature(self._key.sign(signed, ec.ECDSA(hashes.SHA256())))
        return _b64(r.to_bytes(32, "big") + s.to_bytes(32, "big"))


class Keys:
    """igni server's answer for each person's active phone keys; ``down`` when it can't be reached."""

    def __init__(self) -> None:
        self.of_person: dict[str, list[DeviceKey]] = {}
        self.down = False
        self.asked: list[str] = []

    async def of(self, person: str) -> list[DeviceKey]:
        self.asked.append(person)
        if self.down:
            raise DeviceKeysUnavailable("igni server could not be reached")
        return list(self.of_person.get(person, []))


class SignedDocChain(FakeDocChain):
    """The fake, keeping its decision log's entries and its chain's head."""

    def __init__(self) -> None:
        super().__init__()
        self.entries: list[dict[str, Any]] = []
        self.head_n = 1
        self.head_hash = HEAD_HASH

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("DocChain is down")
        path = request.url.path
        if request.method == "GET" and path.endswith("/chain"):
            return httpx.Response(
                200, json={"ok": True, "head_n": self.head_n, "head_hash": self.head_hash}
            )
        if request.method == "GET" and path.endswith("/decisions"):
            doc = self.docs[path.split("/")[4]]
            return httpx.Response(
                200,
                json={
                    "head_n": self.head_n,
                    "versions": [{"n": 1, "state": doc["state"]}],
                    "entries": self.entries,
                },
            )
        return super().handler(request)


@pytest.fixture
def docchain() -> SignedDocChain:
    return SignedDocChain()


@pytest.fixture
def keys() -> Keys:
    return Keys()


@pytest.fixture
def settled() -> Settled:
    return Settled()


@pytest.fixture
def approvals(tmp_path, docchain: SignedDocChain, keys: Keys, settled: Settled):
    async def access() -> tuple[str, str]:
        return "https://docchain.test", AGENT_TOKEN

    clock = Clock()
    clock.now = 1_800_000_000.0  # 2027-01-15T08:00:00Z
    built = DocChainApprovals(
        db=Database(tmp_path / "state.db"),
        access=access,
        orchestrator=None,
        person=lambda: PERSON,
        clock=clock,
    )
    built.client = DocChainClient(access, transport=httpx.MockTransport(docchain.handler))
    built.publisher = DocChainPublisher(built.store, built.client)
    built.intake = DecisionIntake(
        built.store, built.client, settled, signed=SignedApproval(keys, lambda: ORG), clock=clock
    )
    ApprovalsInEffect.publish(ApprovalsPolicy(docchain_project=PROJECT), None)
    yield built
    ApprovalsInEffect.publish(None, None)


def _asked(requirement_id: str, *, tier: int, signed_from_tier: int | None) -> PendingRequirement:
    request = msg.HITLRequest(
        requirement_id=requirement_id,
        tool_name="deploy",
        friendly_name="Deploy",
        tool_args={"env": "prod"},
        details="Deploy to prod",
        tier=tier,
        signed_from_tier=signed_from_tier,
        policy_etag='W/"7"',
        action_digest="d" * 64,
        nonce="n-" + requirement_id,
    )
    return PendingRequirement(req=object(), run_id="run-1", request=request)


async def _published(
    approvals: DocChainApprovals,
    requirement_id: str = "req-1",
    *,
    tier: int = 3,
    signed_from_tier: int | None = 2,
) -> None:
    asked = _asked(requirement_id, tier=tier, signed_from_tier=signed_from_tier)
    assert await approvals.asked("chat-1", requirement_id, asked)
    assert await approvals.publisher.publish_due() == 1


def _payload(**changes: Any) -> dict[str, Any]:
    """``igni.approval.v1`` for req-1, as igni mobile signs it."""
    payload = {
        "kind": "igni.approval.v1",
        "org": ORG,
        "approver": PERSON,
        "docchain_slug": "s-req-1",
        "version_hash": HEAD_HASH,
        "action_digest": "d" * 64,
        "nonce": "n-req-1",
        "decision": "approve",
        "reason": "",
        "device_key_id": "",
        "signed_at": "2027-01-15T07:59:58Z",
    }
    payload.update(changes)
    return payload


def _approval(
    phone: Phone | None,
    *,
    by: str = PERSON,
    signer: Phone | None = None,
    signed: bytes | None = None,
    **changes: Any,
) -> dict[str, Any]:
    """DocChain's ``approve`` entry of version 1, signed by ``signer`` (``phone`` unless named)."""
    entry: dict[str, Any] = {
        "seq": 2,
        "kind": "approve",
        "version_n": 1,
        "actor_kind": "person",
        "actor_id": by,
        "actor_name": "Ada",
        "acting_for": "",
        "device_key_id": None,
        "signed_payload": None,
        "signature": None,
        "reason": "",
        "created_at": RECORDED,
    }
    if phone is not None:
        body = signed or rfc8785.dumps(_payload(approver=by, device_key_id=phone.kid, **changes))
        entry.update(
            device_key_id=phone.kid,
            signed_payload=_b64(body),
            signature=(signer or phone).sign(body),
        )
    return entry


async def _decided(approvals, docchain: SignedDocChain, *entries: dict[str, Any]) -> str:
    docchain.entries = list(entries)
    docchain.decide("req-1", "approved")
    ask = approvals.store.get("req-1")
    return await approvals.intake.read(ask)


def _refused(approvals) -> str:
    refused = approvals.store.get("req-1").refused
    assert refused, "why the approval was not acted on is recorded"
    return refused


# ── A valid signature runs the call ───────────────────────────────


async def test_an_approval_signed_on_the_approvers_phone_runs_the_call(
    approvals, docchain, keys, settled
):
    phone = Phone()
    keys.of_person[PERSON] = [phone.listed()]
    await _published(approvals)

    read = await _decided(approvals, docchain, _approval(phone))

    assert read == "settled: approve"
    assert settled.calls == [("chat-1", "req-1", True)]
    assert keys.asked == [PERSON]
    assert approvals.store.get("req-1").refused is None


async def test_a_named_approvers_signature_runs_it(approvals, docchain, keys, settled):
    ApprovalsInEffect.publish(ApprovalsPolicy(docchain_project=PROJECT, approvers=(CFO,)), None)
    phone = Phone()
    keys.of_person[CFO] = [phone.listed()]
    await _published(approvals)

    assert await _decided(approvals, docchain, _approval(phone, by=CFO)) == "settled: approve"
    assert settled.calls == [("chat-1", "req-1", True)]


async def test_one_valid_signature_among_others_is_enough(approvals, docchain, keys, settled):
    phone = Phone()
    keys.of_person[PERSON] = [phone.listed()]
    await _published(approvals)

    read = await _decided(approvals, docchain, _approval(None), _approval(phone))

    assert read == "settled: approve"


# ── What does not run it ──────────────────────────────────────────


async def _waits(approvals, docchain, settled, *entries: dict[str, Any]) -> str:
    read = await _decided(approvals, docchain, *entries)
    assert read.startswith("waits: "), read
    assert settled.calls == [], "nothing runs"
    assert approvals.store.get("req-1").settled is None, "the ask still waits"
    return _refused(approvals)


async def test_an_unsigned_approval_waits(approvals, docchain, keys, settled):
    keys.of_person[PERSON] = [Phone().listed()]
    await _published(approvals)

    assert "not signed on a phone" in await _waits(approvals, docchain, settled, _approval(None))


async def test_an_approval_docchain_says_is_approved_but_has_no_entry_waits(
    approvals, docchain, settled
):
    await _published(approvals)

    assert "no approval" in await _waits(approvals, docchain, settled)


async def test_a_key_that_is_not_the_approvers_waits(approvals, docchain, keys, settled):
    mine, theirs = Phone(), Phone()
    keys.of_person[PERSON] = [mine.listed()]
    keys.of_person[CFO] = [theirs.listed()]
    await _published(approvals)

    refused = await _waits(approvals, docchain, settled, _approval(theirs))

    assert f"key {theirs.kid} is not an active phone key of {PERSON}" in refused


async def test_a_signature_by_another_key_than_the_one_named_waits(
    approvals, docchain, keys, settled
):
    mine, other = Phone(), Phone()
    keys.of_person[PERSON] = [mine.listed()]
    await _published(approvals)

    refused = await _waits(approvals, docchain, settled, _approval(mine, signer=other))

    assert "does not verify" in refused


async def test_a_revoked_phones_key_waits(approvals, docchain, keys, settled):
    phone = Phone()
    keys.of_person[PERSON] = []  # revoked: igni server lists it no more (SRV-8)
    await _published(approvals)

    assert "not an active phone key" in await _waits(approvals, docchain, settled, _approval(phone))


async def test_the_quick_key_does_not_approve_above_tier_1(approvals, docchain, keys, settled):
    quick = Phone(role="quick")
    keys.of_person[PERSON] = [quick.listed()]
    await _published(approvals, tier=2, signed_from_tier=1)

    assert "quick key approves tier 1 only" in await _waits(
        approvals, docchain, settled, _approval(quick)
    )


async def test_the_quick_key_approves_tier_1(approvals, docchain, keys, settled):
    quick = Phone(role="quick")
    keys.of_person[PERSON] = [quick.listed()]
    await _published(approvals, tier=1, signed_from_tier=1)

    assert await _decided(approvals, docchain, _approval(quick)) == "settled: approve"


async def test_a_person_the_ask_does_not_name_waits(approvals, docchain, keys, settled):
    phone = Phone()
    keys.of_person[CFO] = [phone.listed()]
    await _published(approvals)

    assert "not a person this ask names" in await _waits(
        approvals, docchain, settled, _approval(phone, by=CFO)
    )


async def test_an_app_approving_waits(approvals, docchain, keys, settled):
    phone = Phone()
    keys.of_person[PERSON] = [phone.listed()]
    await _published(approvals)
    entry = _approval(phone) | {"actor_kind": "app"}

    assert "not a person this ask names" in await _waits(approvals, docchain, settled, entry)


@pytest.mark.parametrize(
    ("changes", "wrong"),
    [
        ({"nonce": "n-req-2"}, "nonce"),
        ({"action_digest": "e" * 64}, "action_digest"),
        ({"docchain_slug": "s-req-2"}, "docchain_slug"),
        ({"version_hash": "g" * 64}, "version_hash"),
        ({"org": "org-other"}, "org"),
    ],
    ids=["another-ask", "another-call", "another-document", "another-version", "another-org"],
)
async def test_a_signature_lifted_from_another_ask_waits(
    approvals, docchain, keys, settled, changes, wrong
):
    phone = Phone()
    keys.of_person[PERSON] = [phone.listed()]
    await _published(approvals)

    refused = await _waits(approvals, docchain, settled, _approval(phone, **changes))

    assert f"does not match this approval: {wrong}" in refused


async def test_a_signed_rejection_recorded_as_an_approval_waits(approvals, docchain, keys, settled):
    phone = Phone()
    keys.of_person[PERSON] = [phone.listed()]
    await _published(approvals)

    refused = await _waits(approvals, docchain, settled, _approval(phone, decision="reject"))

    assert "does not match this approval: decision" in refused


async def test_a_tampered_payload_waits(approvals, docchain, keys, settled):
    phone = Phone()
    keys.of_person[PERSON] = [phone.listed()]
    await _published(approvals)
    entry = _approval(phone, decision="reject")
    # The signature is the phone's, over a rejection; the payload is changed to say approve.
    entry["signed_payload"] = _b64(rfc8785.dumps(_payload(device_key_id=phone.kid)))

    assert "does not verify" in await _waits(approvals, docchain, settled, entry)


async def test_a_reason_changed_after_signing_waits(approvals, docchain, keys, settled):
    phone = Phone()
    keys.of_person[PERSON] = [phone.listed()]
    await _published(approvals)
    entry = _approval(phone) | {"reason": "ok by me"}

    assert "does not match this approval: reason" in await _waits(
        approvals, docchain, settled, entry
    )


async def test_a_version_that_is_not_the_head_waits(approvals, docchain, keys, settled):
    phone = Phone()
    keys.of_person[PERSON] = [phone.listed()]
    await _published(approvals)
    docchain.head_n = 2

    assert "does not end at the version" in await _waits(
        approvals, docchain, settled, _approval(phone)
    )


async def test_bytes_not_in_canonical_form_wait(approvals, docchain, keys, settled):
    phone = Phone()
    keys.of_person[PERSON] = [phone.listed()]
    await _published(approvals)
    loose = json.dumps(_payload(device_key_id=phone.kid), indent=1).encode()

    assert "canonical (JCS) form" in await _waits(
        approvals, docchain, settled, _approval(phone, signed=loose)
    )


async def test_a_payload_with_a_field_more_waits(approvals, docchain, keys, settled):
    phone = Phone()
    keys.of_person[PERSON] = [phone.listed()]
    await _published(approvals)
    more = rfc8785.dumps(_payload(device_key_id=phone.kid, tier=3))

    assert "not an igni.approval.v1 payload" in await _waits(
        approvals, docchain, settled, _approval(phone, signed=more)
    )


async def test_a_signature_made_long_before_it_was_recorded_waits(
    approvals, docchain, keys, settled
):
    phone = Phone()
    keys.of_person[PERSON] = [phone.listed()]
    await _published(approvals)

    assert "more than five minutes" in await _waits(
        approvals, docchain, settled, _approval(phone, signed_at="2027-01-15T07:50:00Z")
    )


async def test_a_recorded_time_without_a_zone_waits(approvals, docchain, keys, settled):
    phone = Phone()
    keys.of_person[PERSON] = [phone.listed()]
    await _published(approvals)
    entry = _approval(phone) | {"created_at": "2027-01-15T08:00:00"}

    assert "not a time with a zone" in await _waits(approvals, docchain, settled, entry)


async def test_an_approval_refused_then_signed_runs(approvals, docchain, keys, settled):
    phone = Phone()
    keys.of_person[PERSON] = [phone.listed()]
    await _published(approvals)
    await _waits(approvals, docchain, settled, _approval(None))

    assert await _decided(approvals, docchain, _approval(phone)) == "settled: approve"
    assert settled.calls == [("chat-1", "req-1", True)]


# ── Below the signing tier, and what runs nothing ─────────────────


@pytest.mark.parametrize(
    ("tier", "signed_from_tier"), [(1, 2), (3, None)], ids=["below-the-tier", "no-signing-tier"]
)
async def test_below_the_signing_tier_an_unsigned_approval_runs_as_before(
    approvals, docchain, keys, settled, tier, signed_from_tier
):
    await _published(approvals, tier=tier, signed_from_tier=signed_from_tier)

    assert await _decided(approvals, docchain, _approval(None)) == "settled: approve"
    assert settled.calls == [("chat-1", "req-1", True)]
    assert keys.asked == [], "no keys are read"


async def test_an_unsigned_rejection_at_the_signing_tier_declines_as_before(
    approvals, docchain, keys, settled
):
    await _published(approvals)
    docchain.decide("req-1", "rejected")

    assert await approvals.intake.read(approvals.store.get("req-1")) == "settled: decline"
    assert settled.calls == [("chat-1", "req-1", False)]
    assert keys.asked == []


# ── When igni server can't say which keys are whose ───────────────


def _item() -> ServiceEvent:
    return ServiceEvent(
        event_id="e1",
        extension_id="igni.docchain",
        type="approval_decided",
        payload={"slug": "s-req-1"},
    )


async def test_with_the_key_service_down_the_ask_waits_and_is_read_again(
    approvals, docchain, keys, settled
):
    phone = Phone()
    keys.of_person[PERSON] = [phone.listed()]
    keys.down = True
    await _published(approvals)
    docchain.entries = [_approval(phone)]
    docchain.decide("req-1", "approved")
    events = DocChainDecisionEvents(lambda: approvals.intake, None)

    handling = await events(_item())

    assert not handling.handled, "the item is kept, to be read again"
    assert "phone keys could not be read" in handling.reason
    assert settled.calls == []
    assert approvals.store.get("req-1").settled is None

    keys.down = False
    assert (await events(_item())).handled
    assert settled.calls == [("chat-1", "req-1", True)]


async def test_with_the_key_service_down_a_window_attaching_runs_nothing(
    approvals, docchain, keys, settled
):
    phone = Phone()
    keys.of_person[PERSON] = [phone.listed()]
    keys.down = True
    await _published(approvals)
    docchain.entries = [_approval(phone)]
    docchain.decide("req-1", "approved")

    await approvals.intake.on_attach("chat-1")

    assert settled.calls == []
    assert approvals.store.get("req-1").settled is None


async def test_with_no_way_to_read_keys_nothing_at_the_tier_runs(tmp_path, docchain, settled):
    async def access() -> tuple[str, str]:
        return "https://docchain.test", AGENT_TOKEN

    built = DocChainApprovals(
        db=Database(tmp_path / "state.db"), access=access, orchestrator=None, person=lambda: PERSON
    )
    built.client = DocChainClient(access, transport=httpx.MockTransport(docchain.handler))
    built.publisher = DocChainPublisher(built.store, built.client)
    built.intake = DecisionIntake(built.store, built.client, settled)
    ApprovalsInEffect.publish(ApprovalsPolicy(docchain_project=PROJECT), None)
    try:
        await _published(built)
        phone = Phone()
        read = await _decided(built, docchain, _approval(phone))
    finally:
        ApprovalsInEffect.publish(None, None)

    assert read.startswith("waits: ")
    assert settled.calls == []


# ── igni server's key set, read by the real reader ────────────────


class IgniServer:
    """``GET /v1/directory/people/{id}/device-keys``: active phones only, 404 for a non-member."""

    def __init__(self) -> None:
        self.phones: dict[str, list[Phone]] = {}
        self.revoked: set[str] = set()
        self.status = 200
        self.down = False
        self.calls: list[tuple[str, str]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.url.path, request.headers.get("authorization", "")))
        if self.down:
            raise httpx.ConnectError("igni server is down")
        if self.status != 200:
            return httpx.Response(self.status)
        person = request.url.path.split("/")[4]
        if person not in self.phones:
            return httpx.Response(404, json={"detail": "Not a member of this organisation"})
        keys = [p.jwk() for p in self.phones[person] if p.kid not in self.revoked]
        return httpx.Response(200, json={"keys": keys})


def _reader(server: IgniServer) -> IgniServerDeviceKeys:
    signed_in = SignedInServer(
        api_url=lambda: "https://igni.test",
        session=lambda: IgniSession(access_token="person-token", org_id=ORG),
    )
    return IgniServerDeviceKeys(signed_in, transport=httpx.MockTransport(server.handler))


async def test_the_reader_lists_the_persons_active_phone_keys():
    server = IgniServer()
    kept, revoked = Phone(), Phone()
    server.phones[PERSON] = [kept, revoked]
    server.revoked.add(revoked.kid)

    listed = await _reader(server).of(PERSON)

    assert [key.kid for key in listed] == [kept.kid]
    assert server.calls == [(f"/v1/directory/people/{PERSON}/device-keys", "Bearer person-token")]


async def test_the_reader_finds_no_keys_for_a_non_member():
    assert await _reader(IgniServer()).of("u-stranger") == []


@pytest.mark.parametrize("status", [401, 403, 500, 503])
async def test_the_reader_is_unavailable_when_igni_server_does_not_list_them(status):
    server = IgniServer()
    server.status = status

    with pytest.raises(DeviceKeysUnavailable, match=str(status)):
        await _reader(server).of(PERSON)


async def test_the_reader_is_unavailable_when_igni_server_is_down():
    server = IgniServer()
    server.down = True

    with pytest.raises(DeviceKeysUnavailable, match="could not be reached"):
        await _reader(server).of(PERSON)


async def test_the_reader_is_busy_while_it_asks_and_not_after():
    """igni is not suspended mid-read: the read holds a busy lease until it is answered."""
    server = IgniServer()
    server.phones[PERSON] = [Phone()]
    held: list[str] = []
    answer = server.handler

    def handler(request: httpx.Request) -> httpx.Response:
        held.extend(lease.holder for lease in ActivityRegistry.shared().busy())
        return answer(request)

    server.handler = handler  # type: ignore[method-assign]

    await _reader(server).of(PERSON)

    assert "igni-server" in held
    assert "igni-server" not in [lease.holder for lease in ActivityRegistry.shared().busy()]


async def test_the_reader_is_unavailable_when_nobody_is_signed_in():
    reader = IgniServerDeviceKeys(
        SignedInServer(api_url=lambda: "https://igni.test", session=lambda: None)
    )

    with pytest.raises(DeviceKeysUnavailable, match="nobody is signed in"):
        await reader.of(PERSON)


async def test_a_phone_revoked_in_igni_server_stops_its_approval(approvals, docchain, settled):
    server = IgniServer()
    phone = Phone()
    server.phones[PERSON] = [phone]
    server.revoked.add(phone.kid)
    approvals.intake = DecisionIntake(
        approvals.store,
        approvals.client,
        settled,
        signed=SignedApproval(_reader(server), lambda: ORG),
        clock=lambda: 1_800_000_000.0,
    )
    await _published(approvals)

    assert "not an active phone key" in await _waits(approvals, docchain, settled, _approval(phone))

    server.revoked.clear()
    assert await _decided(approvals, docchain, _approval(phone)) == "settled: approve"
