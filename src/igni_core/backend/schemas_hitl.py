"""Typed schemas for the HITL resolution pipeline.

Extracted from :mod:`igni_core.backend.hitl_controller` — the
previous free-function module carried the ``RunRequirement``
protocol, the ``StreamFactory`` type alias, and a stringly-typed
``decision.action`` compare inline. Every one of those seams lives
here as an enum / Pydantic model / Protocol so the wire↔domain
boundary is a real conversion, not an implicit ``str`` compare.

Sibling convention: mirrors :mod:`schemas_pause` /
:mod:`schemas_run` — one schemas module per top-level pipeline
(pause / run / hitl).

Consumers:

* :class:`RunRequirement` — structural type for the opaque Agno
  requirement object. Only three attributes are actually touched
  (``tool_execution``, ``confirm()``, ``reject(note)``).
* :class:`PausedRun` — structural type for Agno's paused-run event.
* :class:`RequirementTool` — the tool name + args a requirement asks
  about, read once from Agno's optional ``tool_execution``.
* :class:`ResolvedBatch` — the main-team requirements one
  ``resolve_batch`` call answered, with their run and the errors.
* :class:`StreamFactory` — type alias for the callback that wraps
  a live team-stream in a HITL-aware multiplexer.
* :class:`HitlAction` — domain-side enum replacing the stringly-
  typed ``decision.action`` compare in the old
  ``_apply_agno_decision``. The wire keeps ``Literal["confirm",
  "reject"]``; the enum is domain-only.
* :class:`ToolCallArgs` — typed replacement for the raw
  ``dict[str, Any]`` ``tool_args`` payload at the RPC wire seam.
  ``extra='allow'`` because tool arg keys vary per tool.
* :class:`PersistChoiceResult` — return type of
  :meth:`HitlPermissions.persist_choice`. Replaces the
  previous ``None``-return + ``contextlib.suppress`` at the caller.
* :class:`ApplyDecisionResult` — return type of
  :meth:`AgnoDecisionApplier.apply`. Replaces the ``msg.Error |
  None`` return of the old ``_apply_agno_decision`` so the
  wire/domain split is real (wire ``msg.Error`` is built at the
  caller, not inside the applier).
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from enum import Enum
from typing import Any, Protocol

from agno.models.response import ToolExecution
from pydantic import BaseModel, ConfigDict, Field

from igni_core.core.config.tool_permissions import PermissionLevel
from igni_core.protocol import messages as msg
from igni_core.protocol.json_value import JSON_OBJECT_EXTRA


class RunRequirement(Protocol):
    """Structural type for the Agno HITL requirement objects the
    controller handles.

    Agno owns the real class (a private module symbol); this
    ``Protocol`` names the three attributes we actually touch so
    callers get real static coverage without importing an internal
    Agno symbol that could move.
    """

    tool_execution: ToolExecution | None

    def confirm(self) -> None: ...

    def reject(self, note: str) -> None: ...


class PausedRun(Protocol):
    """Structural type for Agno's paused-run event, as the HITL
    pipeline reads it: the run and the requirements still open."""

    @property
    def run_id(self) -> str | None: ...

    @property
    def active_requirements(self) -> list[RunRequirement]: ...


class RequirementTool(BaseModel):
    """The tool call a :class:`RunRequirement` asks about.

    Agno's ``tool_execution`` is optional and its fields nullable;
    this reads them once into a name and arguments that are always
    there (empty when Agno left them out).
    """

    model_config = ConfigDict(frozen=True)

    name: str = ""
    args: dict[str, Any] = {}

    @classmethod
    def of(cls, req: RunRequirement) -> RequirementTool:
        """The tool ``req`` asks about, or an empty one."""
        execution = req.tool_execution
        if execution is None:
            return cls()
        return cls(name=execution.tool_name or "", args=execution.tool_args or {})


class ResolvedBatch(BaseModel):
    """The main-team requirements one ``resolve_batch`` call answered.

    ``requirements`` all belong to ``run_id`` (the first run a decision
    in the batch named); ``errors`` are what the person is told about
    the decisions that could not be applied.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True)

    requirements: list[Any] = []
    run_id: str | None = None
    errors: list[msg.Error] = []
    #: The calls the person rejected: Agno's continuation streams no tool
    #: events for them, so the backend sends the window their cards.
    declined: list[RequirementTool] = []
    #: The calls the person approved that were refused all the same: their
    #: arguments were no longer the ones approved. Carded like ``declined``.
    unbound: list[RequirementTool] = []
    #: The calls whose approval request expired before anyone answered it
    #: (CORE-7). Carded like ``declined``.
    expired: list[RequirementTool] = []

    def claim(self, run_id: str | None) -> bool:
        """Whether a requirement of ``run_id`` can join this batch.

        The first requirement to ask fixes the batch's run (whether or
        not its decision then applies); every later one must share it.
        """
        if self.run_id is None:
            self.run_id = run_id
            return True
        return self.run_id == run_id


class HitlAnswerCheck(BaseModel):
    """What answering a batch of decisions announces before it runs: refusals, or each answer.

    ``errors`` non-empty means nothing is answered: every request keeps
    waiting. Otherwise ``resolved`` holds one ``requirement_resolved`` per
    decision, an edited one carrying the arguments before and after.
    """

    errors: list[msg.Error] = []
    resolved: list[msg.RequirementResolved] = []


# Type alias for the stream-factory callback: takes a live
# team-stream AsyncIterator, returns an AsyncIterator of protocol
# messages. Used to inject a HITL-aware multiplexer over the raw
# team.acontinue_run stream.
StreamFactory = Callable[[AsyncIterator[Any]], AsyncIterator[msg.Message]]


class HitlAction(str, Enum):
    """Domain-side enum for the resolver action.

    The wire ``msg.HITLDecision.action`` is a ``str`` field —
    producers may pass :class:`igni_core.protocol.schemas.enums.HITLAction`
    members for autocompletion, but the wire preserves the raw
    literal ``"confirm"``/``"reject"`` for forward-compat. The
    applier converts to this domain-internal enum at the domain
    boundary so downstream dispatch is
    ``HitlAction(decision.action) is HitlAction.CONFIRM`` rather
    than a stringly-typed compare.

    Kept distinct from :class:`msg.HITLAction` (which carries an
    ``UNKNOWN`` safety valve for wire ingest) — the domain enum
    is strict: any un-matched action raises ``ValueError`` at
    ``AgnoDecisionApplier.apply``, and the caller yields an
    ``msg.Error`` frame.
    """

    CONFIRM = "confirm"
    REJECT = "reject"


class ToolCallArgs(BaseModel):
    """The arguments of a tool call, as a JSON object.

    Each tool defines its own keys; any key is accepted and kept. The
    common ones are named below; leave out the ones the tool does not
    use.
    """

    # ``extra='allow'`` preserves every provided key so the downstream
    # ToolPermissions.check reads them unchanged.
    model_config = ConfigDict(extra="allow", json_schema_extra=JSON_OBJECT_EXTRA)

    command: str = Field(default="", description="Shell command, for shell tools.")
    file_path: str = Field(default="", description="File path, for file read/write/edit tools.")
    url: str = Field(default="", description="URL, for web-fetch tools.")
    query: str = Field(default="", description="Search query, for search tools.")

    def as_dict(self) -> dict[str, Any]:
        """Lower back to a plain ``dict`` for callees that still
        take a ``dict[str, Any]`` (``ToolPermissions.check`` and
        the rule builders). Empty string defaults are dropped so
        the callee sees the same shape it did pre-refactor."""
        data = self.model_dump()
        return {k: v for k, v in data.items() if v not in ("", None)}


class PersistChoiceResult(BaseModel):
    """Return type of :meth:`HitlPermissions.persist_choice`.

    Replaces the previous ``None``-return + ``contextlib.suppress``
    at the caller. ``ok=False`` means we hit a malformed
    requirement or an unrecognised choice — the caller logs the
    reason at debug and moves on; a genuine bug still bubbles from
    a distinct ``TypeError``/``AttributeError`` outside the guarded
    section.
    """

    ok: bool
    rule: str = ""
    level: PermissionLevel | None = None
    reason: str = ""


class ApplyDecisionResult(BaseModel):
    """Return of :meth:`AgnoDecisionApplier.apply`.

    ``ok=False`` means the underlying ``req.confirm()`` /
    ``req.reject()`` raised — the caller
    (:meth:`HitlController.resolve_batch`) yields a wire
    ``msg.Error`` built from ``reason`` and moves on. Keeping the
    wire-message construction at the caller (not inside the
    applier) preserves the wire/domain split: the applier is pure
    domain logic; ``msg.Error`` is wire.
    """

    ok: bool
    reason: str = ""
