"""A decision signed on the approver's phone, checked by igni itself before the call runs (CORE-11).

From an ask's ``signed_from_tier``, DocChain refuses an approval that was not signed on one of the approver's
phones (DC-2). igni does not take DocChain's word for it. Before an approval at that tier runs the call, igni
checks the signature DocChain keeps with the decision against what igni itself asked:

* the entry approves the version igni published, and was made by a person the ask names to decide;
* its key is one of that person's active phone keys, as igni server lists them
  (``GET /v1/directory/people/{user_id}/device-keys``, SRV-2). A revoked phone's keys are not listed (SRV-8).
  The quick key approves tier 1 only;
* the ES256 signature is valid over the signed bytes, which are the RFC 8785 (JCS) form of an
  ``igni.approval.v1`` payload;
* the payload names this organisation, that approver, the ask's DocChain document and version, the call's
  ``action_digest`` and ``nonce`` as igni raised them, ``approve``, the entry's reason, and the key;
* it was signed within five minutes of when DocChain recorded the entry.

The version's hash is the head's, from DocChain's chain read, as igni mobile signs it, so the version decided
must be the head. A refusal leaves the ask waiting, and nothing runs. When igni server can't say which keys a
person has, :class:`DeviceKeysUnavailable` is raised and the ask is read again later; it is never run unchecked.

A rejection, withdrawal or expiry runs nothing, so it is taken as before. Below the signing tier nothing is
checked.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any, Literal, Protocol

import httpx
import rfc8785
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from pydantic import BaseModel, ConfigDict, ValidationError

from igni_core.core.activity.http import BusyAsyncClient
from igni_core.core.approvals.docchain.store import DocChainAsk
from igni_core.extensions.service_token import NotSignedIn
from igni_core.notifications.server_client import SignedInServer

logger = logging.getLogger(__name__)

#: The payload a phone signs.
KIND = "igni.approval.v1"
#: How far ``signed_at`` may be from when DocChain recorded the entry.
SIGNED_AT_SKEW = timedelta(minutes=5)
#: Where igni server lists a person's active phone keys.
DEVICE_KEYS_PATH = "/v1/directory/people/{user_id}/device-keys"


class DeviceKeysUnavailable(Exception):
    """igni server could not say which phone keys a person has: the ask waits, and is read again later."""


class DeviceKey(BaseModel):
    """One active phone key, as igni server lists it: a P-256 JWK with its role."""

    kid: str
    role: Literal["quick", "strong"]
    kty: Literal["EC"] = "EC"
    crv: Literal["P-256"] = "P-256"
    x: str
    y: str

    def verifies(self, signed: bytes, signature: bytes) -> bool:
        """ES256 as JOSE writes it: r and s, 32 bytes each, concatenated."""
        if len(signature) != 64:
            return False
        try:
            key = ec.EllipticCurvePublicNumbers(
                int.from_bytes(_unbase64(self.x), "big"),
                int.from_bytes(_unbase64(self.y), "big"),
                ec.SECP256R1(),
            ).public_key()
            der = encode_dss_signature(
                int.from_bytes(signature[:32], "big"), int.from_bytes(signature[32:], "big")
            )
            key.verify(der, signed, ec.ECDSA(hashes.SHA256()))
        except (InvalidSignature, ValueError):
            return False
        return True


class DeviceKeySet(BaseModel):
    keys: list[DeviceKey] = []


class DeviceKeys(Protocol):
    async def of(self, person: str) -> list[DeviceKey]:
        """``person``'s active phone keys; raises :class:`DeviceKeysUnavailable` when that can't be known."""
        ...


class IgniServerDeviceKeys:
    """A person's active phone keys, read from igni server as the signed-in person, fresh for each check.

    Not kept: a key revoked a moment ago is refused at once. Busy while
    the read is out, as every call igni makes is (``core/activity/http.py``).
    """

    def __init__(
        self,
        server: SignedInServer,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 15.0,
    ) -> None:
        self._server = server
        self._transport = transport
        self._timeout = timeout

    async def of(self, person: str) -> list[DeviceKey]:
        try:
            api_url, session = await self._server.signed_in()
        except NotSignedIn as exc:
            raise DeviceKeysUnavailable(str(exc)) from exc
        path = DEVICE_KEYS_PATH.format(user_id=person)
        try:
            async with BusyAsyncClient(
                timeout=self._timeout, transport=self._transport, busy_holder="igni-server"
            ) as client:
                response = await client.get(
                    f"{api_url}{path}",
                    headers={"Authorization": f"Bearer {session.access_token}"},
                )
        except httpx.HTTPError as exc:
            raise DeviceKeysUnavailable(f"igni server could not be reached: {exc}") from exc
        if response.status_code == 404:
            return []  # not a person of this organisation: no phone of theirs decides here
        if response.status_code != 200:
            raise DeviceKeysUnavailable(f"igni server answered {response.status_code} for {path}")
        try:
            return DeviceKeySet.model_validate_json(response.content).keys
        except ValidationError as exc:
            raise DeviceKeysUnavailable(f"igni server's key set is malformed: {exc}") from exc


class ApprovalPayload(BaseModel):
    """``igni.approval.v1``, exactly: a field more or less is not a payload igni signs."""

    model_config = ConfigDict(extra="forbid", strict=True)

    kind: Literal["igni.approval.v1"]
    org: str
    approver: str
    docchain_slug: str
    version_hash: str
    action_digest: str
    nonce: str
    decision: Literal["approve", "reject"]
    reason: str
    device_key_id: str
    signed_at: str


class SignedApproval:
    """Whether DocChain's approval of an ask is signed on a phone of a person the ask names to decide."""

    def __init__(self, keys: DeviceKeys | None, org: Callable[[], str | None]) -> None:
        self._keys = keys
        self._org = org

    @staticmethod
    def needed(ask: DocChainAsk) -> bool:
        """Whether the ask's tier is at or above the tier its pack wants a decision signed from."""
        tier, signed_from = (
            _whole(ask.document.fields.get("tier")),
            _whole(ask.document.fields.get("signed_from_tier")),
        )
        return tier is not None and signed_from is not None and tier >= signed_from

    async def refusal(
        self, ask: DocChainAsk, decisions: dict[str, Any], chain: dict[str, Any]
    ) -> str | None:
        """Why DocChain's approval may not run the call; None when an approval is signed as it must be.

        Raises :class:`DeviceKeysUnavailable` when igni server can't say whose keys are whose.
        """
        if self._keys is None:
            return "this igni cannot read phone keys, so it cannot check the signature"
        org = self._org()
        if not org:
            return "nobody is signed in to igni, so the organisation is unknown"
        head_hash = str(chain.get("head_hash") or "")
        if chain.get("ok") is not True or chain.get("head_n") != ask.version_n or not head_hash:
            return "DocChain's chain does not end at the version igni asked about"
        named = {a.get("id") for a in ask.document.approvers if a.get("kind") == "person"}
        approvals = [
            entry
            for entry in decisions.get("entries", [])
            if isinstance(entry, dict)
            and entry.get("kind") == "approve"
            and entry.get("version_n") == ask.version_n
        ]
        if not approvals:
            return "DocChain records no approval of this version"
        why: list[str] = []
        for entry in approvals:
            refused = await self._entry_refusal(
                ask, entry, org=org, head_hash=head_hash, named=named
            )
            if refused is None:
                return None
            why.append(refused)
        return "; ".join(why)

    async def _entry_refusal(
        self,
        ask: DocChainAsk,
        entry: dict[str, Any],
        *,
        org: str,
        head_hash: str,
        named: set[str | None],
    ) -> str | None:
        approver = str(entry.get("actor_id") or "")
        if entry.get("actor_kind") != "person" or approver not in named:
            return f"{approver or 'an unnamed actor'} is not a person this ask names to decide"
        kid = str(entry.get("device_key_id") or "")
        signed_text = str(entry.get("signed_payload") or "")
        signature_text = str(entry.get("signature") or "")
        if not (kid and signed_text and signature_text):
            return f"{approver}'s approval is not signed on a phone"
        assert self._keys is not None
        key = next((k for k in await self._keys.of(approver) if k.kid == kid), None)
        if key is None:
            return f"key {kid} is not an active phone key of {approver}"
        tier = _whole(ask.document.fields.get("tier")) or 0
        if key.role == "quick" and tier > 1:
            return f"the quick key approves tier 1 only, and this ask is tier {tier}"
        try:
            signed, signature = _unbase64(signed_text), _unbase64(signature_text)
        except ValueError:
            return "the signed payload or the signature is not base64url"
        if not key.verifies(signed, signature):
            return f"the signature does not verify with {approver}'s key {kid}"
        payload = _payload(signed)
        if isinstance(payload, str):
            return payload
        expected = {
            "org": org,
            "approver": approver,
            "docchain_slug": ask.slug,
            "version_hash": head_hash,
            "action_digest": ask.action_digest,
            "nonce": ask.nonce,
            "decision": "approve",
            "reason": str(entry.get("reason") or ""),
            "device_key_id": kid,
        }
        wrong = [name for name, value in expected.items() if getattr(payload, name) != value]
        if wrong:
            return f"the signed payload does not match this approval: {', '.join(wrong)}"
        signed_at, recorded = _time(payload.signed_at), _time(entry.get("created_at"))
        if signed_at is None or recorded is None:
            return "when it was signed, or when DocChain recorded it, is not a time with a zone"
        if abs(signed_at - recorded) > SIGNED_AT_SKEW:
            return "it was signed more than five minutes from when DocChain recorded it"
        return None


def _payload(signed: bytes) -> ApprovalPayload | str:
    """The payload signed, or why it isn't one."""
    try:
        held = json.loads(signed.decode("utf-8"))
        canonical = rfc8785.dumps(held)
    except (UnicodeError, ValueError, RecursionError, rfc8785.CanonicalizationError):
        return "what was signed is not JSON in canonical (JCS) form"
    if canonical != signed:
        return "what was signed is not in canonical (JCS) form"
    try:
        return ApprovalPayload.model_validate(held)
    except ValidationError:
        return f"what was signed is not an {KIND} payload"


def _time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else None


def _whole(value: object) -> int | None:
    """A tier as a whole number, whether DocChain or igni wrote it as a number or as text."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _unbase64(value: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except (binascii.Error, ValueError) as exc:
        raise ValueError("not base64url") from exc


__all__ = [
    "DEVICE_KEYS_PATH",
    "KIND",
    "DeviceKey",
    "DeviceKeySet",
    "DeviceKeys",
    "DeviceKeysUnavailable",
    "IgniServerDeviceKeys",
    "SignedApproval",
]
