"""The group's main agent, as its pack's main entry carries it."""

from __future__ import annotations

import logging
import re
from typing import ClassVar

from pydantic import BaseModel, ConfigDict, ValidationError

from igni_core.core.config.group_policy.entry import GroupPolicyEntry
from igni_core.core.config.group_policy.layout import GroupPolicyLayout

logger = logging.getLogger(__name__)

# The frontmatter split ``entry.py`` uses, so a body reads the same either way.
_FRONTMATTER_RE = re.compile(r"^---\s*\n(?:(.*?)\n)?---\s*\n?(.*)", re.DOTALL)


class MainAgentEntry(BaseModel):
    """The main agent's prompt, default model and the specialists it may call."""

    model_config = ConfigDict(frozen=True)

    DIRECTORY: ClassVar[str] = "main-agent"
    """The kind directory the entry is written under."""
    FILE: ClassVar[str] = "igni.json"
    """The one file in it."""

    prompt: str
    """The prompt body, placeholders unfilled."""
    model: str | None = None
    """The main agent's default model; ``None`` keeps the session's."""
    agents: list[str] | None = None
    """The agents it may see and spawn; ``None`` is every agent."""

    @classmethod
    def from_entry(cls, entry: GroupPolicyEntry) -> MainAgentEntry:
        """The main entry's fields; the prompt is its markdown body, frontmatter dropped."""
        match = _FRONTMATTER_RE.match(entry.content)
        body = match.group(2) if match else entry.content
        return cls(prompt=body.strip(), model=entry.model or None, agents=entry.agents)

    @classmethod
    def read(cls, layout: GroupPolicyLayout) -> MainAgentEntry | None:
        """The main entry the cached pack shipped, or ``None`` when it shipped none."""
        path = layout.dir_for(cls.DIRECTORY) / cls.FILE
        try:
            return cls.model_validate_json(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValidationError) as exc:
            logger.warning("group policy: the main agent entry is unreadable: %s", exc)
            return None
