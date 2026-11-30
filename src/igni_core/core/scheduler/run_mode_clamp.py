"""The mode a scheduled run starts in, once the organisation's policy at fire time has its say."""

from __future__ import annotations

from typing import ClassVar

from pydantic import BaseModel, ConfigDict

from igni_core.core.config.permission_eval.mode_policy import ModePolicy
from igni_core.core.config.permission_eval.schemas import PermissionMode
from igni_core.core.scheduler.run_mode import TaskRunMode


class RunModeClamp(BaseModel):
    """The task's run mode, and the permission mode its run may actually take."""

    model_config = ConfigDict(frozen=True)

    _NAMES: ClassVar[dict[PermissionMode, str]] = {
        PermissionMode.DEFAULT: "Ask",
        PermissionMode.BYPASS_PERMISSIONS: "Auto",
        PermissionMode.DONT_ASK: "Strict",
        PermissionMode.PLAN: "Plan",
        PermissionMode.ACCEPT_EDITS: "Accept edits",
    }

    asked: TaskRunMode
    effective: PermissionMode

    @classmethod
    def at_fire(cls, asked: TaskRunMode, policy: ModePolicy | None) -> RunModeClamp:
        """``asked``, held to ``policy`` as it reads now: the policy may have changed since."""
        wanted = asked.permission_mode
        if policy is None or policy.refusal(wanted) is None:
            return cls(asked=asked, effective=wanted)
        return cls(asked=asked, effective=policy.clamp_start(wanted))

    def held_to(self, policy: ModePolicy | None) -> RunModeClamp:
        """This clamp, held to ``policy`` too: the stricter of the two holds."""
        if policy is None or policy.refusal(self.effective) is None:
            return self
        return self.model_copy(update={"effective": policy.clamp_start(self.effective)})

    @property
    def clamped(self) -> bool:
        """Whether the run is stricter than its task asked."""
        return self.effective is not self.asked.permission_mode

    @property
    def note(self) -> str:
        """What the person is told when the policy changed the mode; empty when it did not."""
        if not self.clamped:
            return ""
        return (
            f"Your organisation's policy does not allow {self.asked.label} now, "
            f"so this run ran as {self._NAMES[self.effective]}."
        )


__all__ = ["RunModeClamp"]
