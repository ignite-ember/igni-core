"""The permission mode a workflow run's own policy decides its calls in.

A leaf: the permission evaluator reads it on every call, and imports
nothing back from here.
"""

from __future__ import annotations

from contextvars import ContextVar, Token
from typing import TYPE_CHECKING, ClassVar

if TYPE_CHECKING:
    from igni_core.core.config.permission_eval.schemas import PermissionMode


class RunPermissionMode:
    """Held around a run's agent calls, so only the calls it makes see it."""

    _var: ClassVar[ContextVar[PermissionMode | None]] = ContextVar(
        "igni_run_permission_mode", default=None
    )

    @classmethod
    def current(cls) -> PermissionMode | None:
        """The run's mode where the call is decided; ``None`` outside a run's policy."""
        return cls._var.get()

    @classmethod
    def enter(cls, mode: PermissionMode) -> Token[PermissionMode | None]:
        return cls._var.set(mode)

    @classmethod
    def leave(cls, token: Token[PermissionMode | None]) -> None:
        cls._var.reset(token)


__all__ = ["RunPermissionMode"]
