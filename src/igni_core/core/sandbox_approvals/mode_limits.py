"""The organisation's mode limits in effect, as the latest read of its tiers published them.

A leaf: the permission evaluator clamps every call's mode by it, and
imports nothing back from here.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar

if TYPE_CHECKING:
    from igni_core.core.config.permission_eval.mode_policy import ModePolicy
    from igni_core.core.config.permission_eval.schemas import PermissionMode


class ModeLimits:
    """``allow_bypass`` and the mode floor in effect now; ``None`` before any were read."""

    _limits: ClassVar[ModePolicy | None] = None

    @classmethod
    def set(cls, limits: ModePolicy | None) -> None:
        cls._limits = limits

    @classmethod
    def current(cls) -> ModePolicy | None:
        """The limits in effect; ``None`` before any were read."""
        return cls._limits

    @classmethod
    def clamp(cls, mode: PermissionMode) -> PermissionMode:
        """``mode`` as the limits in effect allow it; ``unchecked`` needs limits that allow it."""
        limits = cls._limits
        if limits is None:
            # Late: this leaf imports nothing back at load time. No limits read
            # is no organisation's word, and the empty policy keeps unchecked shut.
            from igni_core.core.config.permission_eval.mode_policy import ModePolicy

            limits = ModePolicy()
        return limits.clamp(mode)


__all__ = ["ModeLimits"]
