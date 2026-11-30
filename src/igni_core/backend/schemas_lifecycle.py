"""Typed schemas for the lifecycle pipeline (startup / interrupted-run /
shutdown).

Extracted from :mod:`igni_core.backend.server_lifecycle` — the
previous module passed a bare ``(str, list[str])`` pair to
``RunController.set_interrupted_summary`` and lowered
``BackendServer.shutdown`` cleanup steps through four opaque
``contextlib.suppress(Exception)`` blocks with no observable
outcome. Every dict / tuple / silent-swallow that flows across a
lifecycle boundary lives here as a Pydantic model so mypy + Ruff +
Pydantic validation give schema coverage at every seam.

Sibling convention: mirrors :mod:`schemas_run` / :mod:`schemas_hitl`
/ :mod:`schemas_history` — one schemas module per top-level
pipeline.

Consumers:

* :class:`InterruptedRunSummary` — replaces the loose
  ``(summary_text: str, ids_to_drop: list[str])`` pair currently
  handed from ``LifecycleController.detect_interrupted_run`` to
  ``RunController.set_interrupted_summary``. One value, one type.
* :class:`InterruptedTurn` — one user turn the interrupted-run recap
  names: its text, when it arrived, and the pending row it came from.
* :class:`AgnoRunSnapshot` — boundary adapter that absorbs Agno's
  dynamic attribute shape once (``run_id`` / ``status`` / ``tools``
  / ``content``) so the rest of the lifecycle code reads real
  fields instead of scattered ``getattr(..., None)`` probes.
* :class:`SessionEndPayload` — the typed hook payload replacing
  the raw ``{'session_id': ...}`` dict at
  ``LifecycleController.shutdown``. Semantically distinct from
  :class:`StopHookPayload` in :mod:`schemas_run` (SESSION_END fires
  on server shutdown; STOP fires per-run) — they happen to share a
  shape today but the domains diverge so keep them separate.
* :class:`ShutdownResult` — typed replacement for the four
  ``contextlib.suppress(Exception)`` blocks inside
  ``LifecycleController.shutdown``. Cleanup failures become
  observable outcomes (``errors`` list) instead of silent
  swallows.
* :class:`RehydrateOutcome` — typed per-step result returned by
  :class:`RehydrateController` methods. Replaces the seven bare
  ``except Exception → logger.debug → return`` swallows that used
  to hide startup-recovery failures. :meth:`LifecycleController.startup`
  accumulates the five outcomes and emits a single INFO summary
  so failed steps are observable without breaking the best-effort
  contract (no re-raise). Scoped strictly to rehydrate via the
  ``step`` ``Literal`` — do NOT grow this into a generic result
  type; misuse becomes a type error at the call site.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field

from igni_core.core.config.cli_overrides import CliOverrides


class AgnoRunSnapshot(BaseModel):
    """Boundary adapter over Agno's ``session.runs[-1]`` object.

    Agno's per-run objects aren't a stable public schema — the
    fields are dynamic (some versions expose ``tools``, others
    ``tool_calls``; ``content`` may be a str or a list). The
    previous ``detect_interrupted_run`` reached into four such
    fields via ``getattr(..., None)`` at four scattered call
    sites. This adapter absorbs the shape once at the boundary so
    downstream code reads real fields.

    Built via :meth:`from_agno_run` rather than direct validation
    because Agno's run objects aren't guaranteed to be Pydantic-
    compatible types.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    run_id: str | None = None
    status: str | None = None
    tool_names: list[str] = Field(default_factory=list)
    content_preview: str = ""

    @classmethod
    def from_agno_run(cls, run: Any) -> AgnoRunSnapshot:
        """Extract a typed snapshot from an opaque Agno run object.

        Single site for all the ``getattr(run, X, None)`` probing —
        if Agno's shape shifts across versions, the fix lands here
        rather than in four scattered lines.
        """
        run_id = getattr(run, "run_id", None)
        status_val = getattr(run, "status", None)
        # ``status`` may be an enum; stringify for storage.
        status_str: str | None
        status_str = None if status_val is None else getattr(status_val, "value", str(status_val))

        tool_names: list[str] = []
        for t in getattr(run, "tools", None) or []:
            name = getattr(t, "tool_name", None) or "?"
            tool_names.append(str(name))

        content = getattr(run, "content", None) or ""
        if not isinstance(content, str):
            content = str(content)
        content_preview = content[:400]

        return cls(
            run_id=str(run_id) if run_id is not None else None,
            status=status_str,
            tool_names=tool_names,
            content_preview=content_preview,
        )


class InterruptedTurn(BaseModel):
    """One user turn the interrupted-run recap names.

    The turn's text, when it was received, and the pending row it came from
    — enough to say whether the model already sees the turn.
    """

    message_id: str
    text: str
    received_at: int


class InterruptedRunSummary(BaseModel):
    """One-shot summary + drop list produced by ``detect_interrupted_run``.

    Replaces the ``(summary_text, ids_to_drop)`` positional pair
    threaded from ``LifecycleController.detect_interrupted_run`` to
    ``RunController.set_interrupted_summary``. The pair is one
    semantic value ("what to tell the agent + which pending rows
    to drop after it acknowledges"), so it lives as one type.

    ``recap`` is the factual part of the ``<system-context>`` note
    the run pipeline splices into the next user prompt: what was
    interrupted, what had been asked, and why it stopped.
    ``pending_ids_to_drop`` is the list of pending-message row ids
    the ``PendingMessageJournal`` drains once the summary is
    consumed.

    The closing instruction is **not** part of ``recap``, because
    it is only true in one of the two deliveries. The recap is
    built at startup, when nobody has spoken yet, but it is handed
    to the model on the next ``run_message`` — with the user's new
    message one line below it. Telling the agent "the user has not
    yet sent a new message" there was false at the only moment it
    was ever read, and it offered a choice between three options
    while the actual instruction sat underneath. :meth:`render`
    picks the ending that matches the delivery.
    """

    recap: str
    pending_ids_to_drop: list[str] = Field(default_factory=list)
    asked: list[InterruptedTurn] = Field(default_factory=list)
    error: str | None = None
    snapshot: AgnoRunSnapshot | None = None

    #: Closing line when the recap arrives on its own — a resume with
    #: no new user text. This is the case the original wording described.
    AWAITING_USER: ClassVar[str] = (
        "The user has not yet sent a new message. Decide whether to continue, "
        "recap what you found, or ask for direction."
    )

    #: Closing line when the recap rides along with a new user message,
    #: which is what every delivery through ``RunController`` actually is.
    WITH_USER_MESSAGE: ClassVar[str] = (
        "Their message below was sent after that. Answer it, and take the "
        "interrupted work into account — you cannot see how far it got."
    )

    def render(self, *, awaiting_user: bool) -> str:
        """The recap plus the closing line that is true of this delivery."""
        ending = self.AWAITING_USER if awaiting_user else self.WITH_USER_MESSAGE
        return f"{self.recap} {ending}"

    def without(self, asked: list[InterruptedTurn]) -> InterruptedRunSummary | None:
        """The summary naming ``asked`` alone; ``None`` when it has nothing left to say.

        The recap is built at startup and delivered with the next message; a
        turn it names may reach the history in between — a run that was
        continued after the restart ends, and its turn is in the history the
        model is shown. Naming it again would show the model the same turn
        twice, so the turns the history already holds are dropped here, and a
        recap with nothing left to say is not delivered at all.
        """
        if not asked and self.error is None and self.snapshot is None:
            return None
        return self.model_copy(
            update={
                "asked": asked,
                "recap": self.recap_text([turn.text for turn in asked], self.error, self.snapshot),
            }
        )

    @staticmethod
    def recap_text(asked: list[str], error: str | None, snapshot: AgnoRunSnapshot | None) -> str:
        """The recap's factual part, from the turns it names and what stopped them."""
        parts = ["Previous run was interrupted before completion."]
        if len(asked) == 1:
            parts.append(f"The user had asked: {asked[0]!r}.")
        elif asked:
            questions = "; ".join(asked)
            parts.append(f"The user had pending question(s): {questions!r}.")
        if error:
            parts.append(f"Reason: {error!r}.")
        if snapshot is not None:
            if snapshot.tool_names:
                parts.append(f"Tool calls completed: {', '.join(snapshot.tool_names)}.")
            if snapshot.content_preview.strip():
                parts.append(f"Partial response so far: {snapshot.content_preview!r}.")
        return " ".join(parts)


class SessionEndPayload(BaseModel):
    """Payload dict for the ``SessionEnd`` hook fire.

    Structurally identical to :class:`StopHookPayload` in
    :mod:`schemas_run` — kept separate on purpose. STOP fires
    after a run naturally ends (per-run event); SESSION_END fires
    when the whole server shuts down (per-session event). Merging
    them would collapse a real semantic distinction the hook
    plugins may key off.
    """

    session_id: str


RehydrateStep = Literal[
    "event_log",
    "orphan_processes",
    "plan_decisions",
    "todos",
    "plan_store",
    "queued_messages",
]


class RehydrateOutcome(BaseModel):
    """Typed per-step result for :class:`RehydrateController` methods.

    Replaces the seven ``try/except → logger.debug → return`` swallows
    that used to hide startup-recovery failures inside the module.
    :meth:`LifecycleController.startup` accumulates the outcomes and
    logs a single summary so ops / tests can pin which step failed.

    * ``ok`` — ``True`` iff the step ran to completion without an
      unhandled exception. A ``no-op`` (nothing to rehydrate) is
      still ``ok=True`` with an empty ``reason``.
    * ``step`` — one of the five rehydrate concerns; misuse is
      caught by the ``Literal`` type.
    * ``reason`` — human-readable failure string on ``ok=False``, or
      a short skip-cause on ``ok=True`` (e.g. ``"no persistence"``,
      ``"already populated"``). Read at INFO in the summary line.
    """

    ok: bool
    step: RehydrateStep
    reason: str | None = None


class ShutdownResult(BaseModel):
    """Outcome of :meth:`LifecycleController.shutdown`.

    Replaces the four bare ``contextlib.suppress(Exception)``
    blocks. Each cleanup step reports whether it succeeded plus
    the human-readable error string on failure. Callers that
    previously treated shutdown as a fire-and-forget still get
    that behaviour (the controller catches per-step) but the
    outcome is now observable — ops / tests / logs can pin which
    step failed instead of guessing at "shutdown seems to hang
    sometimes".

    Behaviour lives on this class rather than on the caller so
    each shutdown step just names the transition it made
    (``result.mark_hook_fired()``) instead of poking the field
    directly — data + operations kept together.
    """

    hook_fired: bool = False
    pool_cleaned: bool = False
    mcp_disconnected: bool = False
    scheduler_stopped: bool = False
    errors: list[str] = Field(default_factory=list)

    def mark_hook_fired(self) -> None:
        """Record that the ``SESSION_END`` hook fired successfully."""
        self.hook_fired = True

    def mark_pool_cleaned(self) -> None:
        """Record that ephemeral pool cleanup completed."""
        self.pool_cleaned = True

    def mark_mcp_disconnected(self) -> None:
        """Record that all MCP clients disconnected."""
        self.mcp_disconnected = True

    def mark_scheduler_stopped(self) -> None:
        """Record that the scheduler background runner stopped."""
        self.scheduler_stopped = True

    def record_error(self, label: str, exc: BaseException) -> None:
        """Append a labelled error string for a failed shutdown step."""
        self.errors.append(f"{label}: {exc}")


class RehydrateOutcomeSet(BaseModel):
    """Bag of :class:`RehydrateOutcome` values from a single startup.

    Owns the summary log ceremony that used to live on
    :class:`LifecycleController` as ``_log_rehydrate_summary``.
    The controller calls ``RehydrateOutcomeSet.of(*outcomes).log(logger)``.
    """

    outcomes: list[RehydrateOutcome] = Field(default_factory=list)

    @classmethod
    def of(cls, *outcomes: object) -> RehydrateOutcomeSet:
        """Ergonomic constructor — filters non-Outcome inputs.

        Production code passes real :class:`RehydrateOutcome` values.
        Test fixtures that bind ``AsyncMock()`` to
        ``BackendServer._rehydrate_*`` (without configuring
        ``return_value``) resolve to ``MagicMock`` / ``None`` at await
        time. Silently dropping those keeps the production type strict
        without forcing every mock to spell out a full outcome payload.
        """
        return cls(outcomes=[o for o in outcomes if isinstance(o, RehydrateOutcome)])

    def log(self, target: logging.Logger) -> None:
        """Emit a single INFO / WARNING summary line for the batch."""
        failed = [o for o in self.outcomes if not o.ok]
        if failed:
            details = ", ".join(f"{o.step}={o.reason}" for o in failed)
            target.warning(
                "Rehydrate: %d/%d step(s) failed — %s",
                len(failed),
                len(self.outcomes),
                details,
            )
        else:
            target.info("Rehydrate: %d step(s) ok", len(self.outcomes))


class BackendLaunch(BaseModel):
    """How a backend process was asked to start: its CLI flags, resolved.

    ``socket_path`` and ``ws_port`` choose the transport (both together
    mirror one session to both); ``ws_token`` is the launcher's per-launch
    secret every WebSocket connection must offer, ``None`` for an Origin
    check only (``transport/ws_auth.py``).
    """

    model_config = ConfigDict(frozen=True)

    socket_path: str | None = None
    ws_port: int | None = None
    ws_token: str | None = None
    project_dir: Path
    resume_session_id: str | None = None
    additional_dirs: list[Path] | None = None
    #: The settings the backend's command line overrides. Kept, not only
    #: applied at boot: every folder a session of the pool opens loads its
    #: own settings, and these go on top of each (``session_runtime_factory``).
    cli_overrides: CliOverrides | None = None
