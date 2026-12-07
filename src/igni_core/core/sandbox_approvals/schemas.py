"""The approvals policy igni server signs into a VM's pack, and a workflow run's own."""

from __future__ import annotations

import logging

from pydantic import BaseModel, ConfigDict, Field

from igni_core.core.sandbox_approvals.enums import ApprovalsMode

logger = logging.getLogger(__name__)

#: How long a call the guard stops waits for a client under a policy, by default.
DEFAULT_GUARD_WAIT_SECONDS = 300.0


class ApprovalsPolicy(BaseModel):
    """The pack's ``approvals`` claim: the policy of the app's or the space's VM."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    mode: ApprovalsMode = ApprovalsMode.ASK
    #: Who set it, for the audit: ``app <id>`` or ``space <id> of app <id>``.
    set_on: str = ""
    #: Seconds a call the guard stops waits for a client; ``None`` waits for ever.
    guard_wait_seconds: float | None = Field(default=DEFAULT_GUARD_WAIT_SECONDS, ge=0)

    @property
    def label(self) -> str:
        """The policy as the audit names it."""
        return f"{self.mode.value}, {self.set_on}" if self.set_on else self.mode.value

    @classmethod
    def read(cls, value: object) -> ApprovalsPolicy | None:
        """``value`` as a policy; ``None`` when absent or not one this igni reads."""
        if value is None:
            return None
        try:
            return cls.model_validate(value)
        except ValueError:
            # A newer server's policy: asking, as an igni without it would, is the safe side.
            logger.warning("group policy: approvals %r not understood; asking instead", value)
            return None


class RunApprovals(BaseModel):
    """A workflow run's own policy, held to its VM's."""

    model_config = ConfigDict(frozen=True)

    mode: ApprovalsMode
    run_id: str
    guard_wait_seconds: float | None = DEFAULT_GUARD_WAIT_SECONDS

    @property
    def label(self) -> str:
        """The run's policy as the audit names it."""
        return f"{self.mode.value}, workflow run {self.run_id}"


__all__ = ["DEFAULT_GUARD_WAIT_SECONDS", "ApprovalsPolicy", "RunApprovals"]
