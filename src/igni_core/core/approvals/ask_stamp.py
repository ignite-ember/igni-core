"""What an ask carries from the moment it is raised, for as long as it waits.

Five values, fixed when igni puts a call to a person and never read again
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
  it from that tier up.

The stamp travels on the ask's ``HITLRequest`` and in its journal row, so
an ask shown again — to a window attaching, or after a restart — carries
the values it was raised with, whatever the pack says by then.
"""

from __future__ import annotations

import base64
import secrets
from collections.abc import Mapping
from typing import Any, ClassVar

from pydantic import BaseModel, ConfigDict

from igni_core.core.approvals.action_digest import ActionDigest
from igni_core.core.sandbox_approvals.in_effect import ApprovalsInEffect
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

    @classmethod
    def raise_for(cls, tool_name: str, tool_args: Mapping[str, Any]) -> AskStamp:
        """The stamp of an ask about calling ``tool_name`` with ``tool_args``, raised now."""
        policy = ApprovalsInEffect.vm()
        return cls(
            tier=ApprovalTiers.of(policy).tier_of(tool_name, tool_args),
            policy_etag=ApprovalsInEffect.policy_etag(),
            action_digest=ActionDigest.of(tool_name, tool_args),
            nonce=cls.new_nonce(),
            signed_from_tier=policy.require_signed_from_tier if policy is not None else None,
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
        )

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
