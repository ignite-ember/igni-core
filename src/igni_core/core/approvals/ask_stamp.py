"""What an ask carries from the moment it is raised, for as long as it waits.

Six values, fixed when igni puts a call to a person and never read again
from anything that can change meanwhile:

* ``tier`` — how much the call matters, from the group pack's
  ``approvals.tiers`` (:class:`~igni_core.core.sandbox_approvals.tiers.ApprovalTiers`);
* ``policy_etag`` — which pack that was
  (:meth:`~igni_core.core.sandbox_approvals.in_effect.ApprovalsInEffect.policy_etag`);
* ``action_digest`` — the exact call the ask approves
  (:class:`~igni_core.core.approvals.action_digest.ActionDigest`);
* ``nonce`` — 16 random bytes, base64url without padding, new for every ask;
* ``signed_from_tier`` — from which tier the pack wants a decision signed on
  the person's phone (``approvals.require_signed_from_tier``), or none. A
  published ask tells DocChain, which then refuses an unsigned decision on
  it from that tier up;
* ``expires_at`` — when igni stops waiting on a person and declines the ask
  (CORE-7), in Unix seconds: when it was raised plus the ``ttl_seconds`` of
  the tier rule that matched. With none, a pack that sends asks to DocChain
  (``approvals.docchain_project``) gives the 24 hours an ask published there
  always had (:data:`~igni_core.core.sandbox_approvals.schemas.DEFAULT_ASK_TTL_SECONDS`);
  any other ask has none and waits until it is answered, as before.

The stamp travels on the ask's ``HITLRequest`` and in its journal row, so
an ask shown again — to a window attaching, or after a restart — carries
the values it was raised with, whatever the pack says by then.
"""

from __future__ import annotations

import base64
import secrets
import time
from collections.abc import Mapping
from typing import Any, ClassVar

from pydantic import BaseModel, ConfigDict

from igni_core.core.approvals.action_digest import ActionDigest
from igni_core.core.sandbox_approvals.in_effect import ApprovalsInEffect
from igni_core.core.sandbox_approvals.schemas import DEFAULT_ASK_TTL_SECONDS
from igni_core.core.sandbox_approvals.tiers import ApprovalTiers
from igni_core.protocol import messages as msg


class AskStamp(BaseModel):
    """An ask's tier, the policy it was raised under, and the call it approves."""

    model_config = ConfigDict(frozen=True)

    #: Random bytes in a nonce.
    NONCE_BYTES: ClassVar[int] = 16

    tier: int = ApprovalTiers.DEFAULT
    policy_etag: str | None = None
    action_digest: str = ""
    nonce: str = ""
    signed_from_tier: int | None = None
    expires_at: int | None = None

    @classmethod
    def raise_for(
        cls, tool_name: str, tool_args: Mapping[str, Any], *, now: float | None = None
    ) -> AskStamp:
        """The stamp of an ask about calling ``tool_name`` with ``tool_args``, raised ``now`` (the clock's now)."""
        policy = ApprovalsInEffect.vm()
        tiers = ApprovalTiers.of(policy)
        ttl = tiers.ttl_of(tool_name, tool_args)
        if ttl is None and policy is not None and policy.docchain_project:
            ttl = DEFAULT_ASK_TTL_SECONDS
        raised = int(time.time() if now is None else now)
        return cls(
            tier=tiers.tier_of(tool_name, tool_args),
            policy_etag=ApprovalsInEffect.policy_etag(),
            action_digest=ActionDigest.of(tool_name, tool_args),
            nonce=cls.new_nonce(),
            signed_from_tier=policy.require_signed_from_tier if policy is not None else None,
            expires_at=raised + ttl if ttl is not None else None,
        )

    @classmethod
    def of_request(cls, request: msg.HITLRequest) -> AskStamp:
        """The stamp ``request`` was raised with."""
        return cls(
            tier=request.tier,
            policy_etag=request.policy_etag,
            action_digest=request.action_digest,
            nonce=request.nonce,
            signed_from_tier=request.signed_from_tier,
            expires_at=request.expires_at,
        )

    def expired(self, now: float) -> bool:
        """Whether the ask has stopped waiting on a person by ``now`` (Unix seconds)."""
        return self.expires_at is not None and now >= self.expires_at

    @property
    def needs_a_signature(self) -> bool:
        """Whether only a decision signed on the person's phone may allow the call (CORE-6)."""
        return self.signed_from_tier is not None and self.tier >= self.signed_from_tier

    @classmethod
    def new_nonce(cls) -> str:
        """Fresh random bytes, base64url without padding."""
        raw = secrets.token_bytes(cls.NONCE_BYTES)
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    def on(self, request: msg.HITLRequest) -> msg.HITLRequest:
        """``request`` carrying this stamp."""
        return request.model_copy(update=self.model_dump())


__all__ = ["AskStamp"]
