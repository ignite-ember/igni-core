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
    """One live session's mode: the stricter of the mode someone chose and the VM's policy, within the limits."""

    def __init__(
        self,
        perms: Callable[[], PermissionsConfig],
        chosen: Callable[[], PermissionMode | None],
        on_move: Callable[[PermissionMode], None],
    ) -> None:
        self._perms = perms
        self._chosen = chosen
        self._on_move = on_move
        self._applied: tuple[ApprovalsPolicy | None, ModePolicy | None] | None = None

    def start(self) -> None:
        """Put the session in the mode the policy and limits in effect now give it."""
        self._applied = (self._deciding(ApprovalsInEffect.vm()), ApprovalsInEffect.limits())
        self.settle()

    def apply(self, vm: ApprovalsPolicy | None, limits: ModePolicy | None) -> None:
        """Take the policy published now; the mode moves only when the policy or the limits changed.

        A change to the policy's tiers alone is not a change here: a tier
        labels an ask and never moves the mode a call is decided in.
        """
        previous = self._applied
        vm = self._deciding(vm)
        if (vm, limits) == previous:
            return
        self._applied = (vm, limits)
        mode = self.settle()
        before = previous[0] if previous is not None else None
        logger.info(
            "approvals policy in effect (%s → %s); the session's mode is now %s",
            before.label if before is not None else "none",
            vm.label if vm is not None else "none",
            mode.value,
        )

    def settle(self) -> PermissionMode:
        """Move the session to the mode the choice and the policy applied give it now."""
        vm, limits = self._applied if self._applied is not None else (None, None)
        perms = self._perms()
        ApprovalsInEffect.start(perms, vm, limits, self._chosen())
        mode = PermissionMode(perms.mode)
        self._on_move(mode)
        return mode

    @staticmethod
    def _deciding(vm: ApprovalsPolicy | None) -> ApprovalsPolicy | None:
        """``vm`` without what only labels asks."""
        return vm.unlabelled() if vm is not None else None

    def held(self, chosen: PermissionMode | None) -> PermissionMode:
        """The mode ``chosen`` would give the session under the policy applied, without moving it."""
        vm, limits = self._applied if self._applied is not None else (None, None)
        perms = self._perms().model_copy()
        ApprovalsInEffect.start(perms, vm, limits, chosen)
        return PermissionMode(perms.mode)


__all__ = ["LiveSessionPolicy"]
