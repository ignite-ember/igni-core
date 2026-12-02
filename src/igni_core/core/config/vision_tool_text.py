"""The one line a vision model's tool list adds to the frozen tool text: ``read_document`` shows it images."""

from __future__ import annotations

from typing import Any, ClassVar


class VisionToolText:
    """Adds the image line to ``read_document``'s description in a vision model's request, and nothing else."""

    TOOL: ClassVar[str] = "read_document"
    LINE: ClassVar[str] = "PNG, JPEG, GIF and WebP images are read too, and presented visually."
    """Phrased as the description's own "CSV and TSV files are read too", and as Claude's file reader puts images."""

    @classmethod
    def call(
        cls, args: tuple[Any, ...], kwargs: dict[str, Any], *, vision: bool
    ) -> tuple[tuple[Any, ...], dict[str, Any]]:
        """``(args, kwargs)`` with ``tools`` amended for a vision model; unchanged otherwise."""
        tools = kwargs.get("tools")
        if not vision or not tools:
            return args, kwargs
        return args, {**kwargs, "tools": [cls._amended(tool) for tool in tools]}

    @classmethod
    def _amended(cls, tool: Any) -> Any:
        """``tool`` with the image line after its description's first paragraph, if it is ``read_document``."""
        function = tool.get("function") if isinstance(tool, dict) else None
        if not isinstance(function, dict) or function.get("name") != cls.TOOL:
            return tool
        description = function.get("description")
        if not isinstance(description, str) or cls.LINE in description:
            return tool
        first, newline, rest = description.partition("\n")
        amended = f"{first} {cls.LINE}{newline}{rest}"
        return {**tool, "function": {**function, "description": amended}}


__all__ = ["VisionToolText"]
