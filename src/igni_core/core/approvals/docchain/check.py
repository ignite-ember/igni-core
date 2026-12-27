"""Whether what DocChain says of an ask may settle it (CORE-4).

igni acts on a decision only after checking it against what it asked:

* the version decided on is the one igni published: its content, which the
  version's hash commits to, is the ask's binding — its id, tool, the
  call's digest, its nonce and its expiry — exactly as the ask was raised
  (a mismatch is not acted on at all: something other than igni's ask was
  decided);
* the ask has not expired;
* that version's decision state, which DocChain derives from every ledger
  entry under the document's policy: ``approved`` approves the call;
  ``rejected``, ``withdrawn`` or ``expired`` declines it; anything else
  waits.

Not checked yet: a decision signed on the approver's phone (DC-2). When
DocChain's entries carry a signature, it is to be checked here before
anything else: the key active, the approver's, fit for the tier, and the
ES256 signature valid over the entry's JCS bytes.
"""

from __future__ import annotations

import logging
from typing import Any, Literal

from pydantic import BaseModel

from igni_core.core.approvals.docchain.documents import Binding
from igni_core.core.approvals.docchain.store import DocChainAsk

logger = logging.getLogger(__name__)

DECLINED_STATES = {"rejected", "withdrawn", "expired"}


class Verdict(BaseModel):
    how: Literal["approve", "decline", "wait"]
    reason: str = ""


def verdict(
    ask: DocChainAsk, decisions: dict[str, Any], version: dict[str, Any], now: int
) -> Verdict:
    if ask.version_n is None:
        return Verdict(how="wait", reason="not in DocChain yet")
    written = Binding.read(str(version.get("content", "")))
    if (
        written is None
        or written != ask.document.binding
        or written.action_digest != ask.action_digest
        or written.nonce != ask.nonce
        or written.expires_at != ask.expires_at
    ):
        logger.error(
            "DocChain's version of ask %s is not the ask igni raised; not acted on",
            ask.requirement_id,
        )
        return Verdict(how="wait", reason="the version in DocChain is not the ask igni raised")
    state = next(
        (str(v.get("state")) for v in decisions.get("versions", []) if v.get("n") == ask.version_n),
        "pending",
    )
    if state == "approved":
        if now > ask.expires_at:
            return Verdict(how="decline", reason="approved after the ask expired")
        return Verdict(how="approve", reason="approved in DocChain")
    if state in DECLINED_STATES:
        return Verdict(how="decline", reason=f"{state} in DocChain")
    if now > ask.expires_at:
        return Verdict(how="decline", reason="the ask expired before anyone decided")
    return Verdict(how="wait", reason=state)


__all__ = ["Verdict", "verdict"]
