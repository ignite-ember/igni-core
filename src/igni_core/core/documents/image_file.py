"""An image ``read_document`` hands a vision model: PNG, JPEG, GIF or WebP, within what a provider accepts."""

from __future__ import annotations

from pathlib import Path
from typing import ClassVar

from agno.media import Image
from agno.tools.function import ToolResult

from igni_core.core.documents.exceptions import DocumentRefused
from igni_core.core.documents.notes import DocumentNotes
from igni_core.core.utils.image_dimensions import ImageDimensions


class ImageFile:
    """Reads an image file as an image block, refusing one too large to send."""

    EXTENSIONS: ClassVar[frozenset[str]] = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp"})
    """The suffixes read as images: the formats every vision provider igni speaks to takes."""
    MAX_BYTES: ClassVar[int] = 5 * 1024 * 1024
    """The largest image sent: Anthropic's limit for one image."""
    MAX_SIDE: ClassVar[int] = 8000
    """The longest side in pixels a provider accepts."""

    @classmethod
    def claims(cls, path: Path) -> bool:
        """Whether ``path`` is named as one of the image formats."""
        return path.suffix.lower() in cls.EXTENSIONS

    @classmethod
    def read(cls, path: Path) -> ToolResult | None:
        """The image as a tool result, or ``None`` when its bytes are none of the formats."""
        if path.stat().st_size > cls.MAX_BYTES:
            raise DocumentRefused(DocumentNotes.too_large(str(path)))
        data = path.read_bytes()
        mime = cls._mime(data)
        if mime is None:
            return None
        pixels = ImageDimensions.read(path)
        if pixels is not None and max(pixels.width, pixels.height) > cls.MAX_SIDE:
            raise DocumentRefused(DocumentNotes.too_large(str(path)))
        size = f"{pixels.width}x{pixels.height} px" if pixels is not None else ""
        return ToolResult(
            content=DocumentNotes.image(str(path), size),
            images=[Image(content=data, mime_type=mime, format=mime.removeprefix("image/"))],
        )

    @staticmethod
    def _mime(data: bytes) -> str | None:
        """The media type the file's first bytes name, if it is one of the formats."""
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        if data.startswith(b"\xff\xd8\xff"):
            return "image/jpeg"
        if data.startswith((b"GIF87a", b"GIF89a")):
            return "image/gif"
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return "image/webp"
        return None


__all__ = ["ImageFile"]
