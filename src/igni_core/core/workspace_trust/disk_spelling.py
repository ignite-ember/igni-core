"""A folder's path as the disk spells it, so another case of it on macOS names the same folder."""

from __future__ import annotations

import os
import unicodedata
from pathlib import Path


class DiskSpelling:
    """Rewrites each part of a path to its directory entry's own spelling, when that entry is the same file."""

    @classmethod
    def of(cls, path: Path) -> Path:
        """``path`` with every existing part spelled as on disk; the rest as written."""
        spelled = Path(path.anchor)
        parts = path.parts[1:] if path.anchor else path.parts
        for index, part in enumerate(parts):
            entry = cls._entry(spelled, part)
            if entry is None:
                return spelled.joinpath(*parts[index:])
            spelled = spelled / entry
        return spelled

    @classmethod
    def _entry(cls, parent: Path, part: str) -> str | None:
        """The name ``parent`` lists for ``part``, or None when it lists none that is the same file."""
        try:
            names = os.listdir(parent)
        except OSError:
            return None
        if part in names:
            return part
        wanted = cls._folded(part)
        for name in names:
            if cls._folded(name) == wanted and cls._same(parent / name, parent / part):
                return name
        return None

    @staticmethod
    def _folded(name: str) -> str:
        return unicodedata.normalize("NFC", name).casefold()

    @staticmethod
    def _same(listed: Path, written: Path) -> bool:
        try:
            return os.path.samefile(listed, written)
        except OSError:
            return False


__all__ = ["DiskSpelling"]
