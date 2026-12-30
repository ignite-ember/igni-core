"""A person's yes is bound to the exact call it approves.

Every ask carries the digest of its call (:class:`ActionDigest`). When the
person's answer is accepted, the digest it approves is fixed: the ask's own,
or, when the person edited the arguments while approving, the digest of
their arguments. Two checks hold the call to it:

* **When the answer is accepted** (:meth:`ActionBinding.refusal`, from
  ``HitlController`` and ``SubAgentHITLCoordinator``): the call the
  requirement would run must be the approved one. A requirement whose
  arguments changed while it waited — in memory, or in the journal row a
  restart read it back from — is refused instead of confirmed.
* **Just before the call runs** (``ApprovedActionStage`` in the main
  agent's permission pipeline): the approved call is claimed by its digest
  as it reaches the tool hook (:meth:`ApprovedActions.claim`), and the
  arguments it is about to run with — after an extension's ``PreToolUse``
  hook may have rewritten them — must still digest the same.

A refusal reads as every refusal the model knows: ``Blocked: …`` naming
the tool in quotes, only what happened (``core/approvals/declined.py``).
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, ClassVar

from pydantic import BaseModel, ConfigDict

from igni_core.core.approvals.action_digest import ActionDigest

logger = logging.getLogger(__name__)


class ActionBinding(BaseModel):
    """The call a person's yes approves, by its digest."""

    model_config = ConfigDict(frozen=True)

    #: Why the audit says a call was refused for it.
    REASON: ClassVar[str] = "the arguments changed after the person approved the call"

    tool_name: str
    action_digest: str

    @classmethod
    def approved(
        cls,
        tool_name: str,
        asked_digest: str,
        edited_args: Mapping[str, Any] | None = None,
    ) -> ActionBinding | None:
        """What an accepted yes binds: the person's own arguments when they
        edited the call, else the call the ask named.

        ``None`` for an ask raised by an igni from before asks named their
        call (its ``action_digest`` is empty): there is nothing to hold it to.
        """
        if edited_args is not None:
            return cls(tool_name=tool_name, action_digest=ActionDigest.of(tool_name, edited_args))
        if not asked_digest:
            return None
        return cls(tool_name=tool_name, action_digest=asked_digest)

    def holds(self, tool_name: str, tool_args: Mapping[str, Any]) -> bool:
        """Whether calling ``tool_name`` with ``tool_args`` is the approved call."""
        return ActionDigest.of(tool_name, tool_args) == self.action_digest

    def refusal(self, tool_name: str, tool_args: Mapping[str, Any]) -> str:
        """What the model reads when the call about to run is not the approved one; ``""`` when it is."""
        if self.holds(tool_name, tool_args):
            return ""
        logger.warning(
            "approval binding: %s was approved as %s and would have run as %s; refused",
            tool_name,
            self.action_digest,
            ActionDigest.of(tool_name, tool_args),
        )
        return self.blocked_note(tool_name)

    @staticmethod
    def blocked_note(tool_name: str) -> str:
        """The tool result for a call whose arguments changed after the person approved it."""
        return (
            f"Blocked: the arguments of '{tool_name}' changed after the person approved it, "
            "so it was not run."
        )


class ApprovedAction(ActionBinding):
    """An accepted yes for one of the main agent's paused calls, waiting for its call to run."""

    requirement_id: str
    run_id: str = ""


#: ``(action, started_at, ended_at, ok)``: an approved call ran.
RanObserver = Callable[["ApprovedAction", float, float, bool], Awaitable[None]]


class ApprovedActions:
    """The main agent's approved calls that have not reached the tool hook yet.

    Filled when an answer is accepted, emptied as each call reaches the
    hook (:meth:`claim`) and when its run's continuation ends
    (:meth:`forget_run`). Shared by the backend's task and Agno's tool
    calls, so every read and write holds the lock.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._waiting: list[ApprovedAction] = []
        self._ran: list[RanObserver] = []

    def on_ran(self, observer: RanObserver) -> None:
        """Tell ``observer`` what came of each approved call that runs from now on."""
        self._ran.append(observer)

    async def ran(
        self, action: ApprovedAction, started_at: float, ended_at: float, ok: bool
    ) -> None:
        """The approved call ``action`` ran, between those wall-clock times; ``ok`` unless it raised."""
        for observer in self._ran:
            try:
                await observer(action, started_at, ended_at, ok)
            except Exception:  # noqa: BLE001 — what an observer does never changes the call's result
                logger.exception("an approved-call observer failed for %s", action.requirement_id)

    def approve(self, action: ApprovedAction) -> None:
        """``action`` was approved; its call is about to be run."""
        with self._lock:
            self._waiting = [a for a in self._waiting if a.requirement_id != action.requirement_id]
            self._waiting.append(action)

    def claim(self, tool_name: str, tool_args: Mapping[str, Any]) -> ApprovedAction | None:
        """The approved call ``tool_name`` with ``tool_args`` is, taken off the list; ``None`` when it is none.

        Matched by digest: Agno runs a confirmed call with the arguments its
        requirement holds, which the answer's check held to the approved ones.
        """
        with self._lock:
            if not self._waiting:
                return None
            digest = ActionDigest.of(tool_name, tool_args)
            for index, action in enumerate(self._waiting):
                if action.action_digest == digest:
                    return self._waiting.pop(index)
        return None

    def forget_run(self, run_id: str) -> None:
        """``run_id``'s continuation ended: an approved call it did not run is not waited for."""
        with self._lock:
            self._waiting = [a for a in self._waiting if a.run_id != run_id]

    def clear(self) -> None:
        """Wait for no approved call."""
        with self._lock:
            self._waiting.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._waiting)


__all__ = ["ActionBinding", "ApprovedAction", "ApprovedActions"]
