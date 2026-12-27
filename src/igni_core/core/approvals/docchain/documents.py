"""What igni writes to DocChain for an ask, and for what came of it.

The types are DocChain's ``clients/types/agent_action.json`` and
``agent_action_result.json``. A version's fields are not read back by
igni: what an approval binds — the call's digest, the ask's nonce and its
expiry — is the version's content, as RFC 8785 JSON, which the version's
hash commits to. The intake reads it back and compares it with what the ask
was raised with (:mod:`.check`).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import rfc8785
from pydantic import BaseModel, ConfigDict, Field

from igni_core.core.approvals.docchain.secret_values import redacted

ACTION_TYPE = "agent_action"
RESULT_TYPE = "agent_action_result"


def iso(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat()


class Binding(BaseModel):
    """What an approval of the ask binds, as the version's content."""

    model_config = ConfigDict(frozen=True)

    requirement_id: str
    tool: str
    action_digest: str
    nonce: str
    expires_at: int

    def content(self) -> str:
        return rfc8785.dumps(self.model_dump()).decode("utf-8")

    @classmethod
    def read(cls, content: str) -> Binding | None:
        try:
            return cls.model_validate_json(content)
        except ValueError:
            return None


class AskDocument(BaseModel):
    """One ask, as published: the document, its policy and its first version."""

    model_config = ConfigDict(frozen=True)

    project_id: str
    title: str
    #: Who decides: DocChain approvers, ``{"kind": "person", "id": ...}``.
    approvers: list[dict[str, str]] = Field(min_length=1)
    started_by: str
    binding: Binding
    fields: dict[str, Any]

    @classmethod
    def of(
        cls,
        *,
        project_id: str,
        requirement_id: str,
        tool: str,
        summary: str,
        tool_args: dict[str, Any],
        action_digest: str,
        tier: int,
        nonce: str,
        policy_etag: str | None,
        signed_from_tier: int | None = None,
        session_id: str,
        run_id: str,
        started_by: str,
        approvers: list[str],
        expires_at: int,
    ) -> AskDocument:
        binding = Binding(
            requirement_id=requirement_id,
            tool=tool,
            action_digest=action_digest,
            nonce=nonce,
            expires_at=expires_at,
        )
        return cls(
            project_id=project_id,
            title=f"{tool}: {summary}"[:200],
            approvers=[{"kind": "person", "id": who} for who in approvers],
            started_by=started_by,
            binding=binding,
            fields={
                "tool": tool,
                "summary": summary,
                "input": redacted(tool_args),
                "action_digest": action_digest,
                "tier": tier,
                "nonce": nonce,
                "chat_id": session_id,
                "run_id": run_id or requirement_id,
                "requirement_id": requirement_id,
                "started_by": started_by,
                "policy_etag": policy_etag or "none",
                "expires_at": iso(expires_at),
                # Left out where no tier needs a signature: DocChain's agent_action reads its absence so.
                **({"signed_from_tier": signed_from_tier} if signed_from_tier is not None else {}),
            },
        )

    def policy(self) -> dict[str, Any]:
        """One approver for tiers 1 and 2: any of those named. Tier 3's two come later."""
        return {"approvers": self.approvers, "rule": "any"}


class ResultDocument(BaseModel):
    """What came of an approved call, built on the version of the ask it ran under."""

    model_config = ConfigDict(frozen=True)

    project_id: str
    requirement_id: str
    ask_doc_id: str
    ask_n: int
    tool: str
    outcome: str
    started_at: int
    ended_at: int

    @property
    def doc_id(self) -> str:
        return f"{self.ask_doc_id}.result"

    def fields(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "started_at": iso(self.started_at),
            "ended_at": iso(self.ended_at),
        }

    def content(self) -> str:
        return rfc8785.dumps(
            {"requirement_id": self.requirement_id, "tool": self.tool, "outcome": self.outcome}
        ).decode("utf-8")
