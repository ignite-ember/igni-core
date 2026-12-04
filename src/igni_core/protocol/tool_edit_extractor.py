"""Reads the structured change out of an edit tool call's arguments."""

from __future__ import annotations

from typing import Any

from igni_core.protocol.schemas.tool_edit import NotebookOp, ToolEdit
from igni_core.protocol.wire_text_cap import WireTextCap


class ToolEditExtractor:
    """Builds a :class:`ToolEdit` from the arguments of an edit, write or notebook call.

    The tool names and argument names are the real ones: ``core/tools/edit.py``
    (``edit_file``, ``edit_file_replace_all``, ``create_file``), Agno's
    ``FileTools.save_file`` and ``core/tools/notebook/tools.py``.
    """

    _EDITS: frozenset[str] = frozenset({"edit_file", "edit_file_replace_all"})
    _NOTEBOOK_OPS: dict[str, NotebookOp] = {
        "notebook_edit_cell": "edit_cell",
        "notebook_add_cell": "add_cell",
        "notebook_remove_cell": "remove_cell",
    }

    def __init__(self) -> None:
        self._truncated = False

    @classmethod
    def from_call(cls, tool_name: str, tool_args: Any) -> ToolEdit | None:
        """The change the call makes; ``None`` for a call that changes no file."""
        if not isinstance(tool_args, dict):
            return None
        return cls()._build(tool_name, tool_args)

    def _build(self, tool_name: str, args: dict[str, Any]) -> ToolEdit | None:
        if tool_name in self._EDITS:
            return self._edit(tool_name, args)
        if tool_name == "create_file":
            return self._write(args.get("file_path"), args.get("content"))
        if tool_name == "save_file":
            return self._write(args.get("file_name"), args.get("contents"))
        op = self._NOTEBOOK_OPS.get(tool_name)
        return self._notebook(op, args) if op is not None else None

    def _edit(self, tool_name: str, args: dict[str, Any]) -> ToolEdit | None:
        path = self._text(args.get("file_path"))
        if not path:
            return None
        return ToolEdit(
            kind="edit",
            file_path=path,
            old_string=self._capped(args.get("old_string")),
            new_string=self._capped(args.get("new_string")),
            replace_all=tool_name == "edit_file_replace_all",
            truncated=self._truncated,
        )

    def _write(self, raw_path: Any, raw_content: Any) -> ToolEdit | None:
        path = self._text(raw_path)
        if not path:
            return None
        return ToolEdit(
            kind="write",
            file_path=path,
            content=self._capped(raw_content),
            truncated=self._truncated,
        )

    def _notebook(self, op: NotebookOp, args: dict[str, Any]) -> ToolEdit | None:
        path = self._text(args.get("file_path"))
        if not path:
            return None
        raw_source = args.get("new_source") if op == "edit_cell" else args.get("source")
        cell_type = self._text(args.get("cell_type")) if op == "add_cell" else ""
        return ToolEdit(
            kind="notebook",
            file_path=path,
            notebook_op=op,
            cell_index=self._index(args.get("cell_index")),
            cell_type=cell_type or None,
            content=None if op == "remove_cell" else self._capped(raw_source),
            truncated=self._truncated,
        )

    def _capped(self, value: Any) -> str:
        text = self._text(value)
        if WireTextCap.exceeds(text):
            self._truncated = True
        return WireTextCap.cut(text)

    @staticmethod
    def _text(value: Any) -> str:
        return "" if value is None else str(value)

    @staticmethod
    def _index(value: Any) -> int | None:
        try:
            return int(value)
        except (TypeError, ValueError):
            return None


__all__ = ["ToolEditExtractor"]
