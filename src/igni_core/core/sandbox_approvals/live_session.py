"""A live session's permission block, kept in step with the VM's approvals policy."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from igni_core.core.config.permission_eval.schemas import PermissionMode
from igni_core.core.sandbox_approvals.in_effect import ApprovalsInEffect

if TYPE_CHECKING:
    from collections.abc import Callable

    from igni_core.core.config.permission_eval.mode_policy import ModePolicy
    from igni_core.core.config.schemas.permissions import PermissionsConfig
    from igni_core.core.sandbox_approvals.schemas import ApprovalsPolicy

logger = logging.getLogger(__name__)


class LiveSessionPolicy:
    """One live session's permissions, moved to the VM's policy whenever that policy changes.

    A session's mode is written once, when it starts, so a pack that
    lands afterwards never reached it — the normal case for a client
    that connects as soon as its VM is running. This keeps the block in
    step: an unchanged policy leaves the person's own mode alone, and a
    changed one moves the session as a session starting now would.
    """

    def __init__(
        self,
        perms: Callable[[], PermissionsConfig],
        on_move: Callable[[PermissionMode], None] | None = None,
    ) -> None:
        self._perms = perms
        self._on_move = on_move
        self._applied: ApprovalsPolicy | None = None

    def start(self) -> None:
        """Put the session in the policy in effect now, and record it as the one applied."""
        self._applied = ApprovalsInEffect.vm()
        ApprovalsInEffect.start_in_effect(self._perms())

    def apply(self, vm: ApprovalsPolicy | None, limits: ModePolicy | None) -> None:
        """Take the policy published now: the limits always, the mode only when the VM's policy changed."""
        perms = self._perms()
        if vm == self._applied:
            perms.set_mode_policy(limits)
            return
        previous = self._applied
        self._applied = vm
        ApprovalsInEffect.start(perms, vm, limits)
        mode = PermissionMode(perms.mode)
        logger.info(
            "approvals policy changed (%s → %s); the session's mode is now %s",
            previous.label if previous is not None else "none",
            vm.label if vm is not None else "none",
            mode.value,
        )
        if self._on_move is not None:
            self._on_move(mode)


__all__ = ["LiveSessionPolicy"]
