"""Pydantic DTOs consumed by :class:`AuditLogger`.

Kept in a sibling module (``audit_schemas.py``) so:

* The wire shape of an audit-log line lives on the data, not on
  the IO orchestrator. A future non-file sink (JSON transport,
  syslog forwarder, structured-logging bus) can reuse
  :class:`AuditEntry` + :meth:`AuditEntry.to_jsonl_line` without
  importing :class:`AuditLogger`.
* Rule 1 (no raw dicts crossing module boundaries) is enforced
  structurally: :class:`AuditLogger` accepts a single typed
  :class:`AuditEntry` instead of five positional / keyword args
  plus a ``details: dict[str, Any] | None`` bag. The four call
  sites construct the entry via named factory classmethods
  (``AuditEntry.success`` / ``.error`` / ``.blocked`` /
  ``.tool_call``) so the ``status`` / ``details`` fan-out lives
  on the model, not on the caller.
* Pattern 3 (Result-envelope returns) replaces the pre-refactor
  silent ``except OSError: pass``. :meth:`AuditLogger.log`
  returns an :class:`AuditWriteResult` — callers can inspect a
  full-disk / read-only-mount failure but need not (audit is
  fire-and-forget by design).

Every model here is re-exported from
:mod:`igni_core.core.utils.audit` so external callers keep a
single import site — matches the ``update_checker.py`` /
``display.py`` re-export convention.

Wire-format note (breaking change vs. pre-refactor):
:class:`AuditStatus` normalises ``status`` values to lowercase
strings — ``"blocked"`` where the previous
:meth:`AuditLogger.log_blocked` wrote ``"BLOCKED"``. This is the
intended fix (the docstring on the pre-refactor ``log()`` method
already listed the enum as ``success / error / blocked``); any
downstream log-scraper needs to accept both cases during the
transition window.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from enum import Enum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field


class AuditStatus(str, Enum):
    """Typed status value for an audit entry.

    ``str, Enum`` (StrEnum-shaped) so the wire value stays a
    plain string (``AuditEntry.status`` serialises to
    ``"success"`` etc.) while the code path has an enum to switch
    on. Fixes the pre-refactor casing inconsistency where
    :meth:`AuditLogger.log_blocked` wrote ``"BLOCKED"`` uppercase
    while :meth:`log` accepted ``"success"`` / ``"error"``
    lowercase.
    """

    SUCCESS = "success"
    ERROR = "error"
    BLOCKED = "blocked"


# ── Discriminated details union ──────────────────────────────────


class SuccessDetails(BaseModel):
    """Details variant for the happy path.

    Empty payload — the ``status`` field on :class:`AuditEntry`
    already carries the signal. Kept as a distinct type so the
    discriminated union has a symmetric shape and the caller can
    write ``AuditEntry.success(...)`` without threading a
    ``details=None`` sentinel through.
    """

    kind: Literal["success"] = "success"


class ErrorDetails(BaseModel):
    """Details variant for a tool / turn failure.

    Carries the stringified exception in :attr:`error`. Kept as a
    string (not a raw ``Exception`` object) because the audit log
    is a wire format — an ``Exception`` object would not
    round-trip through JSON.
    """

    kind: Literal["error"] = "error"
    error: str
    error_type: str | None = None


class BlockedDetails(BaseModel):
    """Details variant for a policy-blocked tool call.

    Replaces the pre-refactor ``details={"reason": ...}`` dict
    literal at every call site. ``reason`` is required — a
    blocked-without-a-reason entry is a logic bug in the caller.
    """

    kind: Literal["blocked"] = "blocked"
    reason: str


class GuardJudgment(BaseModel):
    """Laya's part in Bypass mode's last check on one call; never the call's text."""

    #: The Laya checkpoint asked.
    checkpoint: str
    #: How long the answer took, in milliseconds, queueing included.
    latency_ms: float
    #: ``judged`` — Laya answered; ``unavailable`` — the rules alone decided.
    outcome: Literal["judged", "unavailable"]
    #: Whether Laya's score reached the threshold; absent when it did not answer.
    flagged: bool | None = None


class ToolCallDetails(BaseModel):
    """Details variant for one tool call: who decided it, and how it went.

    Written for every tool call any agent makes (``core/utils/tool_audit.py``).
    What it holds is what an OpenTelemetry span keeps when content is not
    captured (``core/observability/content.py``): names and decisions, never
    content. So the call's arguments appear by **name only** — a command, a
    path or a request body can carry a secret — and a failure by its
    exception type, not its message, which quotes whatever failed.
    """

    kind: Literal["tool_call"] = "tool_call"
    #: ``allow`` — the call ran; ``deny`` — it was refused before it ran.
    decision: Literal["allow", "deny"]
    #: What made the decision (:class:`~igni_core.core.utils.tool_audit.DecidedBy`).
    decided_by: str
    #: The session's permission mode when the call was decided, when known.
    mode: str | None = None
    #: The permission policy's own reason — a rule or a mode, never an
    #: argument. Only set when the policy evaluator decided, or when Bypass
    #: mode's last check asked the person (then only that it asked).
    reason: str | None = None
    #: The names of the arguments the call was made with; their values are
    #: not recorded.
    arg_names: list[str] = Field(default_factory=list)
    #: How long the tool ran, in milliseconds; absent when it never ran.
    duration_ms: float | None = None
    #: The exception type when the call ran and failed.
    error_type: str | None = None
    #: Laya's judgment when Bypass mode's last check asked it.
    guard: GuardJudgment | None = None
    #: The approvals policy the call was decided under, e.g. ``sandbox, app <id>``; absent for a person's mode.
    approvals: str | None = None
    #: When the person edited the call before approving it: the arguments they changed, added
    #: or removed, by name; their values, before and after, are in the session's run events.
    edited_arg_names: list[str] | None = None


class EditedCall(BaseModel):
    """A paused call the person approved with arguments of their own."""

    #: The arguments whose value the edit changed, added or removed.
    changed: list[str]


class SettledCall(BaseModel):
    """A paused call the permission policy confirmed before it ran."""

    #: The evaluator step that allowed it (``PermissionOutcome.source``).
    source: str
    #: The session's permission mode when it was confirmed, when known.
    mode: str | None = None


class TerminalDetails(BaseModel):
    """Details variant for an interactive terminal opened or closed; never what was typed or shown."""

    kind: Literal["terminal"] = "terminal"
    action: Literal["opened", "closed"] = Field(
        description="`opened` when the shell started, `closed` when it ended."
    )
    terminal_id: str = Field(description="The terminal's id.")
    shell: str = Field(description="The shell it runs.")
    cwd: str = Field(description="The folder it started in.")
    exit_code: int | None = Field(
        default=None, description="The shell's exit code on close; negative for a signal."
    )
    duration_s: float | None = Field(
        default=None, description="How long the terminal was open, in seconds, on close."
    )


AuditDetails = Annotated[
    SuccessDetails | ErrorDetails | BlockedDetails | ToolCallDetails | TerminalDetails,
    Field(discriminator="kind"),
]


# ── Entry + write result ────────────────────────────────────────


class AuditEntry(BaseModel):
    """One typed row of the audit log.

    Constructed via the ``AuditEntry.success`` / ``.error`` /
    ``.blocked`` / ``.tool_call`` factory classmethods — the
    :class:`AuditStatus` value and the matching
    :class:`AuditDetails` variant travel together, so a caller
    can't accidentally construct an ``AuditStatus.BLOCKED`` entry
    with :class:`ErrorDetails` payload.

    :meth:`to_jsonl_line` owns the wire format. The nested
    ``kind`` discriminator field is stripped at serialisation so
    the on-disk JSONL stays byte-compatible with the pre-refactor
    format (no new keys downstream consumers weren't parsing).
    """

    timestamp: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    session_id: str
    agent: str
    tool: str
    status: AuditStatus
    details: AuditDetails | None = None

    # ── Factory classmethods ─────────────────────────────────────

    @classmethod
    def success(cls, *, session_id: str, agent_name: str, tool_name: str) -> AuditEntry:
        """Build a success entry with no details payload."""
        return cls(
            session_id=session_id,
            agent=agent_name,
            tool=tool_name,
            status=AuditStatus.SUCCESS,
            details=None,
        )

    @classmethod
    def error(
        cls,
        *,
        session_id: str,
        agent_name: str,
        tool_name: str,
        error: str,
        error_type: str | None = None,
    ) -> AuditEntry:
        """Build an error entry carrying the stringified exception."""
        return cls(
            session_id=session_id,
            agent=agent_name,
            tool=tool_name,
            status=AuditStatus.ERROR,
            details=ErrorDetails(error=error, error_type=error_type),
        )

    @classmethod
    def blocked(
        cls,
        *,
        session_id: str,
        agent_name: str,
        tool_name: str,
        reason: str,
    ) -> AuditEntry:
        """Build a blocked-by-policy entry."""
        return cls(
            session_id=session_id,
            agent=agent_name,
            tool=tool_name,
            status=AuditStatus.BLOCKED,
            details=BlockedDetails(reason=reason),
        )

    @classmethod
    def tool_call(
        cls,
        *,
        session_id: str,
        agent_name: str,
        tool_name: str,
        details: ToolCallDetails,
    ) -> AuditEntry:
        """Build the entry for one tool call.

        The status follows from the details: a refused call is
        :attr:`AuditStatus.BLOCKED`, one that ran and failed
        :attr:`AuditStatus.ERROR`, one that ran and returned
        :attr:`AuditStatus.SUCCESS`.
        """
        if details.decision == "deny":
            status = AuditStatus.BLOCKED
        elif details.error_type is not None:
            status = AuditStatus.ERROR
        else:
            status = AuditStatus.SUCCESS
        return cls(
            session_id=session_id,
            agent=agent_name,
            tool=tool_name,
            status=status,
            details=details,
        )

    @classmethod
    def terminal(cls, details: TerminalDetails) -> AuditEntry:
        """Build the entry for a terminal the person opened or closed."""
        return cls(
            session_id="",
            agent="person",
            tool="terminal",
            status=AuditStatus.SUCCESS,
            details=details,
        )

    # ── Wire format ──────────────────────────────────────────────

    def to_jsonl_line(self) -> str:
        """Serialise the entry to a single newline-terminated
        JSON line.

        Wire-format guarantees:

        * ``timestamp`` renders as ISO-8601 with timezone
          (``datetime.isoformat()`` output — matches the
          pre-refactor byte-for-byte format).
        * ``details`` is omitted entirely when the entry carries
          no payload (:class:`SuccessDetails` collapses to
          absent) — preserves the pre-refactor
          "``if details: entry['details'] = details``" behaviour.
        * The nested ``kind`` discriminator is stripped so
          downstream log-scrapers don't see a new key.
        """
        payload: dict[str, Any] = {
            "timestamp": self.timestamp.isoformat(),
            "session_id": self.session_id,
            "agent": self.agent,
            "tool": self.tool,
            "status": self.status.value,
        }
        details_payload = self._render_details()
        if details_payload:
            payload["details"] = details_payload
        return json.dumps(payload) + "\n"

    def _render_details(self) -> dict[str, Any]:
        """Return the details payload without the ``kind``
        discriminator. Empty dict when there is nothing to
        record (success entries with no payload) — the caller
        drops the key entirely."""
        if self.details is None:
            return {}
        raw = self.details.model_dump(mode="json", exclude_none=True)
        raw.pop("kind", None)
        return raw


class AuditWriteResult(BaseModel):
    """Pattern-3 return envelope for :meth:`AuditLogger.log`.

    ``ok=True`` on success; ``ok=False`` with a human-readable
    :attr:`reason` on IO failure (full disk, read-only mount,
    permission denied). Callers may inspect the result but need
    not — every current call site discards the return because
    audit is fire-and-forget by design.
    """

    ok: bool
    reason: str | None = None
