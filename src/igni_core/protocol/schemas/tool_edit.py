"""The structured change an edit tool call makes, as the window is shown it.

Carried on ``tool_started`` and on the history's tool turns so a client
can rebuild a conversation's changes to a file. Display only: nothing
here is in the model's context.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

ToolEditKind = Literal["edit", "write", "notebook"]

NotebookOp = Literal["edit_cell", "add_cell", "remove_cell"]


class ToolEdit(BaseModel):
    """What one edit, write or notebook tool call changes, with full values."""

    kind: ToolEditKind = Field(
        description="`edit` replaces text, `write` sets a file's whole contents, `notebook` "
        "changes one cell of a notebook."
    )
    file_path: str = Field(description="The file the call changes, as the call named it.")
    old_string: str | None = Field(
        default=None, description="For an `edit`: the text replaced. Null otherwise."
    )
    new_string: str | None = Field(
        default=None, description="For an `edit`: the text put in its place. Null otherwise."
    )
    replace_all: bool = Field(
        default=False, description="For an `edit`: true when every occurrence is replaced."
    )
    content: str | None = Field(
        default=None,
        description="For a `write`: the file's new contents. For a `notebook` edit or add: the "
        "cell's new source. Null otherwise.",
    )
    notebook_op: NotebookOp | None = Field(
        default=None, description="For a `notebook` change: what is done to the cell."
    )
    cell_index: int | None = Field(
        default=None, description="For a `notebook` change: the cell's index."
    )
    cell_type: str | None = Field(
        default=None, description="For a `notebook` add: `code`, `markdown` or `raw`."
    )
    truncated: bool = Field(
        default=False,
        description="True when a value was cut to the wire's size cap; the change is then "
        "incomplete.",
    )


__all__ = ["NotebookOp", "ToolEdit", "ToolEditKind"]
