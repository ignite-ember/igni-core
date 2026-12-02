"""The interactive terminal's calls: their arguments and answers.

A window opens a shell for the chat it shows, in that chat's folder on
igni's machine, types into it, resizes it and closes it. Coming back to
the chat, it lists the chat's terminals and reattaches to each, with
what it printed meanwhile. What the shell prints comes back on
``terminal_output``; its end on ``terminal_exited``.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from igni_core.backend.rpc_binding import RpcArgs


class TerminalOpenArgs(RpcArgs):
    """Arguments for opening a terminal."""

    cols: int = Field(ge=1, le=1000, description="How many columns wide the terminal is.")
    rows: int = Field(ge=1, le=1000, description="How many rows tall the terminal is.")


class TerminalInputArgs(RpcArgs):
    """Arguments for typing into a terminal."""

    terminal_id: str = Field(description="The terminal to type into, as `terminal_open` named it.")
    data: str = Field(
        description="What to type, exactly as the keyboard sends it: text, `\\r` for Enter, "
        "`\\u0003` for Ctrl-C, escape sequences for the arrow keys."
    )


class TerminalResizeArgs(RpcArgs):
    """Arguments for resizing a terminal."""

    terminal_id: str = Field(description="The terminal to resize.")
    cols: int = Field(ge=1, le=1000, description="Its new width, in columns.")
    rows: int = Field(ge=1, le=1000, description="Its new height, in rows.")


class TerminalListArgs(RpcArgs):
    """Arguments for listing a chat's terminals: none, the chat is the call's session."""


class TerminalAttachArgs(RpcArgs):
    """Arguments for reattaching to a terminal."""

    terminal_id: str = Field(
        description="The terminal to reattach to, as `terminal_list` named it."
    )


class TerminalCloseArgs(RpcArgs):
    """Arguments for closing a terminal."""

    terminal_id: str = Field(description="The terminal to close.")


class TerminalOpened(BaseModel):
    """A terminal that was opened: its id, its shell and where it started."""

    terminal_id: str = Field(
        description="The terminal's id, which its `terminal_output` and `terminal_exited` "
        "pushes carry and every later call names."
    )
    shell: str = Field(description="The shell it runs, as a path or a command name.")
    cwd: str = Field(description="The folder it started in: the chat's project folder.")


class TerminalInfo(BaseModel):
    """A terminal running in a chat."""

    terminal_id: str = Field(description="The terminal's id, which `terminal_attach` names.")
    shell: str = Field(description="The shell it runs, as a path or a command name.")
    cwd: str = Field(description="The folder it started in.")


class TerminalList(BaseModel):
    """A chat's running terminals."""

    terminals: list[TerminalInfo] = Field(
        description="Every terminal running in the chat, in the order they were opened."
    )


class TerminalAttached(BaseModel):
    """A terminal reattached to: what it is, and what it printed before."""

    terminal_id: str = Field(description="The terminal reattached to.")
    shell: str = Field(description="The shell it runs, as a path or a command name.")
    cwd: str = Field(description="The folder it started in.")
    scrollback: str = Field(
        description="What it printed most recently, up to 256 KiB of text, oldest first: "
        "written to the screen before the `terminal_output` pushes that follow."
    )


class TerminalAck(BaseModel):
    """The call was done to the terminal it names."""

    terminal_id: str = Field(description="The terminal the call was done to.")


__all__ = [
    "TerminalAck",
    "TerminalAttachArgs",
    "TerminalAttached",
    "TerminalCloseArgs",
    "TerminalInfo",
    "TerminalInputArgs",
    "TerminalList",
    "TerminalListArgs",
    "TerminalOpenArgs",
    "TerminalOpened",
    "TerminalResizeArgs",
]
