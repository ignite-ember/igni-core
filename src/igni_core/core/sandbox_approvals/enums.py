"""The approvals policies an app's VM, a space or a workflow run can be in."""

from __future__ import annotations

from enum import StrEnum

from igni_core.core.config.permission_eval.mode_policy import MODE_RANK
from igni_core.core.config.permission_eval.schemas import PermissionMode


class ApprovalsMode(StrEnum):
    """How tool calls are approved without a client: ask, by the rules, or in the sandbox."""

    #: Ask a client for every call that needs approval, as without a policy.
    ASK = "ask"
    #: Strict: the rules decide; whatever is not allowed is refused, nothing waits.
    RULES = "rules"
    #: Auto: every call runs; the Bypass guard still stops a dangerous one.
    SANDBOX = "sandbox"

    @property
    def permission_mode(self) -> PermissionMode:
        """The session permission mode this policy applies."""
        return _MODES[self]

    @property
    def is_unattended(self) -> bool:
        """Whether this policy approves or refuses calls without a client."""
        return self is not ApprovalsMode.ASK

    def is_looser_than(self, other: ApprovalsMode) -> bool:
        """Whether this policy lets more run without a person than ``other``."""
        return MODE_RANK[self.permission_mode] > MODE_RANK[other.permission_mode]


_MODES = {
    ApprovalsMode.ASK: PermissionMode.DEFAULT,
    ApprovalsMode.RULES: PermissionMode.DONT_ASK,
    ApprovalsMode.SANDBOX: PermissionMode.BYPASS_PERMISSIONS,
}


__all__ = ["ApprovalsMode"]
