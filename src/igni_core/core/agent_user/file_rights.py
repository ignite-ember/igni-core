"""igni's own file tools, in a cloud VM, open files with the unprivileged user's rights, as its shell would.

igni is root there, so a path the model names (or a link in the project) could reach root's files: the token, the
credentials, the policy. While ``as_agent()`` holds, the calling thread's file-system ids and groups are the user's
(``setfsuid``/``setfsgid`` and the raw ``setgroups`` syscall, all per thread), so the kernel checks every open as it
would for the user, ACLs included. The agent's memory folder stays igni's: ``owner_of`` says which paths keep root.
Nothing changes on a person's own computer.
"""

from __future__ import annotations

import contextlib
import ctypes
import os
import platform
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import ClassVar

from igni_core.core.agent_user.spawn_policy import AgentSpawnPolicy
from igni_core.core.paths import CONFIG_DIR

#: The raw ``setgroups`` syscall's number, which changes the calling thread alone (glibc's changes every thread).
_SETGROUPS: dict[str, int] = {"x86_64": 116, "aarch64": 159, "arm64": 159}


class AgentFileRights:
    """The per-thread switch to the agent user's file rights, and which paths keep igni's own."""

    _libc: ClassVar[ctypes.CDLL | None] = None

    @classmethod
    def applies(cls) -> bool:
        """Whether file tools here act with the agent user's rights (a cloud VM with the user, igni root)."""
        return (
            AgentSpawnPolicy.identity() is not None
            and sys.platform == "linux"
            and os.geteuid() == 0
        )

    @staticmethod
    def owner_of(path: Path) -> Path | None:
        """The resolved path when igni keeps its own rights there (the agent's memory folder), else ``None``.

        A caller that keeps igni's rights acts on the resolved path, never the name it was given: the name can be a
        link the user swaps after the check, the memory folder's own directories cannot.
        """
        resolved = path.expanduser().resolve()
        projects = (Path.home() / CONFIG_DIR / "projects").resolve()
        try:
            rel = resolved.relative_to(projects)
        except ValueError:
            return None
        return resolved if len(rel.parts) >= 2 and rel.parts[1] == "memory" else None

    @staticmethod
    def igni_owns(path: Path) -> bool:
        """Whether ``path``, as named (links not followed), is in one of igni's own places: its home, its managed
        and run folders, its install. igni picks those names itself; a project's are the user's."""
        named = Path(os.path.abspath(path.expanduser()))
        own = (
            Path.home(),
            Path("/etc/igni"),
            Path(os.environ.get("IGNI_RUN_DIR", "/run/igni")),
            Path(sys.prefix),
        )
        return any(named == root or root in named.parents for root in own)

    @classmethod
    @contextlib.contextmanager
    def reading(cls, path: Path) -> Iterator[None]:
        """A read igni makes of a file it found itself (its instructions, rules, settings): with igni's rights in
        its own places, with the agent user's anywhere else, so a link in the project leads nowhere root's."""
        if not cls.applies() or cls.igni_owns(path):
            yield
            return
        with cls.as_agent():
            yield

    @classmethod
    def writing(cls, path: Path) -> contextlib.AbstractContextManager[None]:
        """A write igni makes on its own (a rule it saves, a starter file): the same rights as ``reading``."""
        return cls.reading(path)

    @classmethod
    @contextlib.contextmanager
    def for_path(cls, path: Path) -> Iterator[Path]:
        """The path to act on, with the rights to act on it: the memory folder's resolved path with igni's own,
        anything else as given with the agent user's (where they apply)."""
        if not cls.applies():
            yield path
            return
        kept = cls.owner_of(path)
        if kept is not None:
            yield kept
            return
        with cls.as_agent():
            yield path

    @classmethod
    @contextlib.contextmanager
    def as_agent(cls) -> Iterator[None]:
        """Within it, this thread opens files as the agent user; never ``await`` inside it."""
        identity = AgentSpawnPolicy.identity()
        if identity is None or not cls.applies():
            yield
            return
        libc = cls._load()
        groups = os.getgroups()
        cls._setgroups(libc, list(identity.groups))
        try:
            cls._set(libc.setfsgid, identity.gid)
            try:
                cls._set(libc.setfsuid, identity.uid)
                try:
                    yield
                finally:
                    cls._set(libc.setfsuid, os.geteuid())
            finally:
                cls._set(libc.setfsgid, os.getegid())
        finally:
            cls._setgroups(libc, groups)

    @classmethod
    def _load(cls) -> ctypes.CDLL:
        if cls._libc is None:
            cls._libc = ctypes.CDLL(None, use_errno=True)
        return cls._libc

    @staticmethod
    def _set(fn: Callable[[int], int], wanted: int) -> None:
        """``setfsuid``/``setfsgid``, checked: they answer the old id whatever happens, so ask again."""
        fn(wanted)
        if fn(wanted) != wanted:
            raise PermissionError(f"could not switch the file-system id to {wanted}")

    @staticmethod
    def _setgroups(libc: ctypes.CDLL, groups: list[int]) -> None:
        number = _SETGROUPS.get(platform.machine())
        if number is None:
            raise PermissionError(f"no per-thread setgroups on {platform.machine()}")
        array = (ctypes.c_uint * max(len(groups), 1))(*groups)
        if libc.syscall(number, len(groups), array) != 0:
            raise PermissionError(f"setgroups: {os.strerror(ctypes.get_errno())}")
