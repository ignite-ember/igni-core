"""Ephemeral agent store — the ``.igni/agents.tmp`` lifecycle.

Owns:

* The on-disk ``agents.tmp`` directory (create, rehydrate on
  restart).
* Ephemeral-agent CRUD: register + list + promote to permanent +
  discard + cleanup.

Ephemeral registration writes a ``.md`` file into the tmp dir, then
delegates registration back to the pool via its public API. No
private-attribute reach-in.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, Literal

import yaml

from igni_core.core.agent_user.file_rights import AgentFileRights
from igni_core.core.agents.markdown import AgentMarkdownFile
from igni_core.core.agents.schemas import (
    AgentDefinition,
    AgentEntry,
    AgentPriority,
)
from igni_core.core.paths import CONFIG_DIR
from igni_core.core.tools.registry import ToolRegistry

#: Where a promoted agent goes: the project's ``.igni/agents/`` (committed,
#: shared with the team) or ``.igni/agents.local/`` (ignored, yours only).
PromoteTarget = Literal["project", "personal"]

_PROMOTE_DIRS: dict[str, tuple[str, AgentPriority]] = {
    "project": ("agents", AgentPriority.PROJECT_EMBER),
    "personal": ("agents.local", AgentPriority.PROJECT_LOCAL),
}


def _yaml_scalar(value: str) -> str:
    """``value`` as it goes after ``key: `` in a frontmatter header.

    Written as it is when YAML reads it back as the same one-line string,
    which is every ordinary value, so those files stay as they were. A value
    that would break the header or turn into something else (a colon
    followed by a space, a newline, a leading ``#`` or ``-``, ``null``,
    nothing at all) is quoted.
    """
    if "\n" not in value and "\r" not in value:
        try:
            if yaml.safe_load(f"k: {value}") == {"k": value}:
                return value
        except yaml.YAMLError:
            pass
    return json.dumps(value, ensure_ascii=False)


if TYPE_CHECKING:
    from agno.agent import Agent

    from igni_core.core.agents.pool import AgentPool


class EphemeralAgentStore:
    """Manages agents created mid-session via ``/agents create``.

    Ephemerals live in ``<project>/.igni/agents.tmp/`` as
    ``.md`` files and get :attr:`AgentPriority.EPHEMERAL` — the
    highest priority — so they win against any base entry.
    """

    #: What an ephemeral gets when its creator names no tools.
    #:
    #: Was ``("Read", "Write", "Edit", "Bash", "Grep", "Glob")``. Four
    #: of those left the registry — reading and searching go through
    #: ``Bash`` (``cat`` / ``rg`` / ``find``) — and a default naming
    #: tools the registry rejects fails every ``create_agent`` call
    #: that does not override it.
    DEFAULT_TOOLS: tuple[str, ...] = ("Write", "Edit", "Bash")

    #: How many ephemerals may exist at once unless the caller says otherwise.
    DEFAULT_MAX_EPHEMERAL: ClassVar[int] = 5

    def __init__(
        self,
        project_dir: Path,
        pool: AgentPool,
        max_ephemeral: int = DEFAULT_MAX_EPHEMERAL,
    ) -> None:
        self._dir: Path = project_dir / CONFIG_DIR / "agents.tmp"
        self._pool = pool
        self._max = max_ephemeral

    @property
    def directory(self) -> Path:
        """Path to the on-disk tmp directory."""
        return self._dir

    def owns(self, defn: AgentDefinition) -> bool:
        """Whether ``defn`` was loaded from a file in this store's directory."""
        return bool(defn.source_path and self._dir in defn.source_path.parents)

    @property
    def max_ephemeral(self) -> int:
        return self._max

    @max_ephemeral.setter
    def max_ephemeral(self, value: int) -> None:
        self._max = value

    @property
    def count(self) -> int:
        """Derived — no separate counter to keep in lockstep.

        Was five setters/clearers in the old god-class (AP3).
        Now one source of truth: whatever's tagged EPHEMERAL in
        the pool.
        """
        return sum(
            1 for entry in self._pool.iter_entries() if entry.priority == AgentPriority.EPHEMERAL
        )

    # ── Lifecycle ────────────────────────────────────────────────

    def init(self) -> None:
        """Create the tmp dir and re-load any leftovers from a
        crashed previous session.

        The base pool load path deliberately SKIPS ``agents.tmp``
        so a fresh boot doesn't advertise stale ephemerals. This
        method opts back in explicitly."""
        self._dir.mkdir(parents=True, exist_ok=True)
        self._pool.load_directory(self._dir, AgentPriority.EPHEMERAL)

    # ── CRUD ──────────────────────────────────────────────────────

    @staticmethod
    def _file_stem(name: str) -> str:
        """The agent's file name, without ``.md``: its name where the file system
        can hold it. Under an ASCII locale (a container with no ``LANG``) Linux
        cannot name a file ``jäger.md``, so such a name gets a stable ASCII stem;
        the agent's own name is the one in the file."""
        try:
            name.encode(sys.getfilesystemencoding())
        except UnicodeEncodeError:
            return "agent-" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:16]
        return name

    def register(
        self,
        name: str,
        description: str,
        system_prompt: str,
        tools: list[str] | None = None,
        model: str | None = None,
    ) -> Agent:
        """Create an ephemeral agent, write its ``.md``, and add
        to the pool.

        Uses :meth:`ToolRegistry.normalize_agno_names` to map the
        function-name-to-registry-name aliases and reject unknown
        tools before the file lands on disk.
        """
        if not name or name in {".", ".."} or any(c in name for c in "/\\\0\r\n"):
            raise ValueError(
                f"Invalid agent name {name!r}: it becomes a file name, so it cannot be "
                "empty, '.' or '..', or contain a path separator or a line break."
            )
        if self.count >= self._max:
            raise ValueError(
                f"Ephemeral agent limit reached ({self._max}). "
                f"Promote or remove existing ephemeral agents first."
            )
        if self._pool.get_entry(name) is not None:
            raise ValueError(f"Agent '{name}' already exists in the pool.")

        resolved_tools = ToolRegistry.normalize_agno_names(list(tools or self.DEFAULT_TOOLS))

        md_content = self._render_markdown(
            name=name,
            description=description,
            system_prompt=system_prompt,
            tools=resolved_tools,
            model=model,
        )
        md_path = self._dir / f"{self._file_stem(name)}.md"
        with AgentFileRights.writing(md_path):
            md_path.write_text(md_content, encoding="utf-8")

        definition = AgentMarkdownFile(md_path, prompt_loader=self._pool.prompt_loader).parse()
        self._pool.upsert_entry(AgentEntry(definition=definition, priority=AgentPriority.EPHEMERAL))
        agent = self._pool.get(name)
        assert agent is not None, "an entry upserted a line ago is in the pool"
        return agent

    def list_agents(self) -> list[AgentDefinition]:
        """Ephemeral definitions currently registered in the pool."""
        return [
            entry.definition
            for entry in self._pool.iter_entries()
            if entry.definition.source_path and self._dir in entry.definition.source_path.parents
        ]

    def promote(self, name: str, project_dir: Path, target: str = "project") -> Path:
        """Move an ephemeral's ``.md`` to a permanent agents dir and re-tag it.

        ``target`` is ``"project"`` — ``.igni/agents/``, committed with the
        project and shared with the team — or ``"personal"`` —
        ``.igni/agents.local/``, which ``.igni/.gitignore`` keeps out of git.
        A file already at the destination is not replaced: it is somebody's
        agent, most likely the team's.
        """
        if target not in _PROMOTE_DIRS:
            raise ValueError(
                f"Unknown promote target '{target}': use project (--project) or "
                "personal (--personal)."
            )
        subdir, priority = _PROMOTE_DIRS[target]
        entry = self._pool.get_entry(name)
        if entry is None:
            raise ValueError(self._pool.missing(name))
        defn = entry.definition
        if not defn.source_path or self._dir not in defn.source_path.parents:
            raise ValueError(f"Agent '{name}' is not an ephemeral agent.")

        dest_dir = project_dir / CONFIG_DIR / subdir
        dest_path = dest_dir / defn.source_path.name
        if dest_path.exists():
            raise ValueError(
                f"{dest_path} already exists; rename or remove it, or discard '{name}'."
            )
        dest_dir.mkdir(parents=True, exist_ok=True)

        with AgentFileRights.writing(dest_path):
            shutil.move(str(defn.source_path), str(dest_path))

        defn.source_path = dest_path
        self._pool.upsert_entry(AgentEntry(definition=defn, priority=priority))
        return dest_path

    def discard(self, name: str) -> None:
        """Delete an ephemeral from disk and remove from the pool."""
        entry = self._pool.get_entry(name)
        if entry is None:
            raise ValueError(self._pool.missing(name))
        defn = entry.definition
        if not defn.source_path or self._dir not in defn.source_path.parents:
            raise ValueError(f"Agent '{name}' is not an ephemeral agent.")
        if defn.source_path.exists():
            defn.source_path.unlink()
        self._pool.remove(name)

    def cleanup(self) -> int:
        """Delete every ephemeral from disk + pool. Returns count."""
        ephemeral = self.list_agents()
        for defn in ephemeral:
            if defn.source_path and defn.source_path.exists():
                defn.source_path.unlink()
            self._pool.remove(defn.name)
        return len(ephemeral)

    # ── Internals ────────────────────────────────────────────────

    def _render_markdown(
        self,
        *,
        name: str,
        description: str,
        system_prompt: str,
        tools: list[str],
        model: str | None,
    ) -> str:
        tools_str = ", ".join(tools)
        lines = [
            "---",
            f"name: {_yaml_scalar(name)}",
            f"description: {_yaml_scalar(description)}",
            f"tools: {tools_str}",
        ]
        if model:
            lines.append(f"model: {_yaml_scalar(model)}")
        lines.append("---")
        lines.append(system_prompt)
        lines.append("")
        return "\n".join(lines)


__all__ = ["EphemeralAgentStore"]
