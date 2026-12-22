"""The loosest mode the people using an app may switch to, as the app's signed pack set it.

A leaf like :mod:`mode_limits`: the session's mode switches read it, and it
imports nothing back. Only an app's or a space's pack carries one; a
person's never does, so it is ``None`` everywhere else.
"""

from __future__ import annotations

from typing import ClassVar

from igni_core.core.config.permission_eval.schemas import PermissionMode

#: The modes an app may set as its users' limit, strictest first.
LIMITS: tuple[PermissionMode, ...] = (
    PermissionMode.DEFAULT,
    PermissionMode.ACCEPT_EDITS,
    PermissionMode.BYPASS_PERMISSIONS,
)

#: Strict and Plan sit below every limit, so a limit never closes them.
_STRICTER: frozenset[PermissionMode] = frozenset({PermissionMode.PLAN, PermissionMode.DONT_ASK})


class UserModeLimit:
    """The app's limit in effect now; ``None`` without one."""

    _limit: ClassVar[PermissionMode | None] = None

    @classmethod
    def set(cls, limit: PermissionMode | None) -> None:
        cls._limit = limit if limit in LIMITS else None

    @classmethod
    def current(cls) -> PermissionMode | None:
        return cls._limit

    @classmethod
    def refusal(cls, mode: PermissionMode) -> str | None:
        """Why a person may not switch to ``mode`` here, or ``None`` if they may."""
        limit = cls._limit
        if limit is None or mode in _STRICTER:
            return None
        if mode in LIMITS and LIMITS.index(mode) <= LIMITS.index(limit):
            return None
        return (
            f"Error: {mode.value} is not available here; this app allows modes up to {limit.value}."
        )


__all__ = ["LIMITS", "UserModeLimit"]
