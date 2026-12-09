"""What the agent-definition roots hold, cheaply enough to compare before every step."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

from igni_core.core.agents.loader import AgentDefinitionLoader

if TYPE_CHECKING:
    from pathlib import Path

    from igni_core.core.config.settings import Settings


class RosterRevision:
    """The state of the roots an agent load reads, as one comparable value.

    Nothing is parsed: every ``.md`` file's path, size and modification
    time, in a stable order. Equal revisions mean the same agents would
    load, so a session can ask before each step without loading anything.
    """

    @classmethod
    def of(
        cls, settings: Settings, project_dir: Path, group_dir: Path | None = None
    ) -> tuple[tuple[str, int, int], ...]:
        """The roots' ``.md`` files as ``(path, size, mtime)``, sorted; a root that cannot be read is empty."""
        loader = AgentDefinitionLoader(
            settings=settings, project_dir=project_dir, group_dir=group_dir
        )
        seen: list[tuple[str, int, int]] = []
        for root, _priority in loader.roots():
            try:
                with os.scandir(root) as entries:
                    for entry in entries:
                        if not entry.name.endswith(".md"):
                            continue
                        stat = entry.stat()
                        seen.append((entry.path, stat.st_size, stat.st_mtime_ns))
            except OSError:
                # A root that is not there, or cannot be read, holds no agents.
                continue
        return tuple(sorted(seen))


__all__ = ["RosterRevision"]
