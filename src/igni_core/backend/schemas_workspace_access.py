"""What ``get_workspace_access`` answers."""

from __future__ import annotations

from pydantic import BaseModel, Field


class WorkspaceAccessAnswer(BaseModel):
    """Whether this connection's people may open a terminal and read the project's files."""

    terminal: bool = Field(
        description=(
            "True when this connection may open a terminal and run a command of its own "
            "(`terminal_open`, `run_shell`); false when igni refuses both."
        )
    )
    files: bool = Field(
        description=(
            "True when this connection may read the project's files (`read_file`, "
            "`read_file_bytes`, `search_code`); false when igni refuses them. An uploaded "
            "attachment is readable either way."
        )
    )
    vm: bool = Field(
        description=(
            "True when igni runs in a cloud VM, where the VM's profile on igni server decides "
            "both. False when it runs on the machine of whoever started it."
        )
    )


__all__ = ["WorkspaceAccessAnswer"]
