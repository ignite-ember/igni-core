"""The terminal and files in effect here now, as the latest read of the signed policy set them.

A leaf like :mod:`~igni_core.core.sandbox_approvals.user_modes`: the message
gate reads it on every call, and only :class:`OrganisationPolicy` sets it.
"""

from __future__ import annotations

import logging
import weakref
from typing import ClassVar, Protocol

from igni_core.core.layer import layers
from igni_core.core.sandbox_approvals.mode_limits import ModeLimits
from igni_core.core.workspace_access.schemas import WorkspaceAccess

logger = logging.getLogger(__name__)


class AccessListener(Protocol):
    """Whoever acts when the values may have moved."""

    def access_read(self) -> None:
        """The policy was read again, perhaps on another thread."""


class WorkspaceAccessInEffect:
    """What people may open where igni runs: in a cloud VM, what its profile grants and nothing until that was read."""

    _granted: ClassVar[WorkspaceAccess | None] = None
    _listeners: ClassVar[weakref.WeakSet[AccessListener]] = weakref.WeakSet()

    @classmethod
    def grant(cls, access: WorkspaceAccess | None) -> None:
        """Put ``access`` in effect (``None``: no policy was read) and tell the listeners."""
        cls._granted = access
        for listener in list(cls._listeners):
            try:
                listener.access_read()
            except Exception:
                logger.exception("a listener could not be told of the terminal and files")

    @classmethod
    def listen(cls, listener: AccessListener) -> None:
        """Tell ``listener`` of every read from now on, for as long as something holds it."""
        cls._listeners.add(listener)

    @staticmethod
    def governed() -> bool:
        """Whether a VM profile decides here: igni runs in a cloud VM, not on the person's computer."""
        return not layers.current().runs_on_the_persons_computer()

    @classmethod
    def current(cls) -> WorkspaceAccess:
        """What may be opened now. The organisation's ``allow_terminal: false`` wins over any profile."""
        limits = ModeLimits.current()
        if not cls.governed():
            return WorkspaceAccess(terminal=limits is None or limits.allow_terminal, files=True)
        granted = cls._granted or WorkspaceAccess.closed()
        allowed = limits is not None and limits.allow_terminal
        return granted.model_copy(update={"terminal": granted.terminal and allowed})

    @classmethod
    def terminal_refusal(cls) -> str | None:
        """Why a VM's people get no shell in it now; ``None`` when they do, and off a VM."""
        if not cls.governed() or cls.current().terminal:
            return None
        return "the terminal is not available here"

    @classmethod
    def files_refusal(cls) -> str | None:
        """Why a VM's people may not read its files now; ``None`` when they may, and off a VM."""
        if not cls.governed() or cls.current().files:
            return None
        return "files are not available here"


__all__ = ["AccessListener", "WorkspaceAccessInEffect"]
