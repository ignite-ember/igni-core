"""A session's permission mode as a host reads and sets it, without slash commands."""

from __future__ import annotations

from typing import ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field

from igni_core.backend.rpc_binding import RpcArgs
from igni_core.core.config.permission_eval.schemas import PermissionMode


class PermissionModeState(BaseModel):
    """The mode a session is in, where it started, and which modes the policy allows now."""

    model_config = ConfigDict(extra="forbid")

    #: The names igni's window shows for each mode (the composer's mode chip).
    LABELS: ClassVar[dict[PermissionMode, str]] = {
        PermissionMode.DEFAULT: "Execute",
        PermissionMode.PLAN: "Plan",
        PermissionMode.ACCEPT_EDITS: "Accept edits",
        PermissionMode.BYPASS_PERMISSIONS: "Auto",
        PermissionMode.DONT_ASK: "Don't ask",
        PermissionMode.UNCHECKED: "Unchecked",
    }

    mode: str = Field(
        description="The mode now: `default`, `plan`, `acceptEdits`, `bypassPermissions`, "
        "`dontAsk` or `unchecked`."
    )
    label: str = Field(description="The mode's name as igni's window shows it, e.g. `Auto`.")
    started_in: str = Field(description="The mode the session started in.")
    allowed: list[str] = Field(
        description="The modes the organisation's policy lets this session switch to now."
    )
    locked_by: Literal["organisation", "group"] | None = Field(
        description="Who limits the modes: the organisation's managed settings, its group "
        "policy, or nobody (null)."
    )


class SetPermissionModeArgs(RpcArgs):
    """Arguments for switching a session's permission mode."""

    mode: str = Field(min_length=1, description="The mode to switch to, by its wire value.")


__all__ = ["PermissionModeState", "SetPermissionModeArgs"]
