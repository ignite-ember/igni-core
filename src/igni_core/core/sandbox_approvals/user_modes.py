"""The modes the people using an app may switch to, as the app's signed pack set them.

A leaf like :mod:`mode_limits`: the session's mode switches read it, and it
imports nothing back. Only an app's or a space's pack carries the set; a
person's never does, so it is ``None`` everywhere else. Ask (``default``) is
always open; the agent's own entry into plan mode is not a person's pick.
"""

from __future__ import annotations

from typing import ClassVar

from igni_core.core.config.permission_eval.schemas import PermissionMode

#: The modes an app may open for its users besides Ask, in the order they are stored.
SWITCHABLE: tuple[PermissionMode, ...] = (
    PermissionMode.DONT_ASK,
    PermissionMode.PLAN,
    PermissionMode.ACCEPT_EDITS,
    PermissionMode.BYPASS_PERMISSIONS,
)


class UserModes:
    """The app's set in effect now; ``None`` without one, which leaves every mode to the policy."""

    _open: ClassVar[frozenset[PermissionMode] | None] = None

    @classmethod
    def set(cls, modes: frozenset[PermissionMode] | None) -> None:
        cls._open = None if modes is None else frozenset(m for m in modes if m in SWITCHABLE)

    @classmethod
    def current(cls) -> frozenset[PermissionMode] | None:
        return cls._open

    @classmethod
    def refusal(cls, mode: PermissionMode) -> str | None:
        """Why a person may not switch to ``mode`` here, or ``None`` if they may."""
        opened = cls._open
        if opened is None or mode is PermissionMode.DEFAULT or mode in opened:
            return None
        return f"Error: {mode.value} is not available here."

    @classmethod
    def limits(cls) -> bool:
        """Whether the set closes any mode a person could otherwise pick."""
        return cls._open is not None and cls._open != frozenset(SWITCHABLE)


__all__ = ["SWITCHABLE", "UserModes"]
