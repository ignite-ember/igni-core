"""How a scheduled task's runs treat approvals: Ask, Auto or Strict."""

from __future__ import annotations

from enum import StrEnum

from igni_core.core.config.permission_eval.mode_policy import MODE_RANK
from igni_core.core.config.permission_eval.schemas import PermissionMode


class TaskRunMode(StrEnum):
    """The permission mode a scheduled task's run sessions start in."""

    #: Ask: pause in the run's session for every approval.
    ASK = PermissionMode.DEFAULT.value
    #: Auto: run without asking; deny and ask rules and secret protection still hold.
    AUTO = PermissionMode.BYPASS_PERMISSIONS.value
    #: Strict: never ask; refuse whatever is not allowed.
    STRICT = PermissionMode.DONT_ASK.value

    @property
    def permission_mode(self) -> PermissionMode:
        """The session permission mode this run mode is."""
        return PermissionMode(self.value)

    @property
    def label(self) -> str:
        """The name the person sees: Ask, Auto or Strict."""
        return self.name.capitalize()

    def is_looser_than(self, other: TaskRunMode) -> bool:
        """Whether this mode asks less of the person than ``other``."""
        return MODE_RANK[self.permission_mode] > MODE_RANK[other.permission_mode]

    @classmethod
    def agent_may_set(cls, mode: TaskRunMode) -> bool:
        """Whether the agent may give a task ``mode``: nothing looser than Ask."""
        return not mode.is_looser_than(cls.ASK)


__all__ = ["TaskRunMode"]
