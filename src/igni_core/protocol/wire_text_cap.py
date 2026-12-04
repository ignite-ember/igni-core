"""The size cap on a full value the window is sent (an edit's text, a command's output)."""

from __future__ import annotations


class WireTextCap:
    """Cuts a text sent whole to the window to a bounded size, so no frame grows unbounded."""

    #: The most characters one value carries.
    MAX_CHARS: int = 256 * 1024

    @classmethod
    def cut(cls, text: str) -> str:
        """``text``, cut to :attr:`MAX_CHARS`."""
        return text[: cls.MAX_CHARS]

    @classmethod
    def exceeds(cls, text: str) -> bool:
        """True when ``text`` is longer than the cap."""
        return len(text) > cls.MAX_CHARS


__all__ = ["WireTextCap"]
