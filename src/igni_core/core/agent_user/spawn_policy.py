"""Every command igni starts in a cloud VM runs as the image's unprivileged user.

igni stays root (its settings, credentials, token and policy are root's), and so a command a person
approves cannot change them. Every child process goes through ``subprocess.Popen`` (asyncio's, agno's
and the MCP SDK's included), so the policy is one subclass put in its place: a child igni does not mark
``privileged()`` gets the user's ids, groups and environment. Nothing changes on a person's own
computer, or in an image without the user (docs/design/non-root-agent-commands.md).
"""

from __future__ import annotations

import contextlib
import logging
import os
import subprocess
from collections.abc import Iterator
from contextvars import ContextVar
from pathlib import Path
from typing import Any, ClassVar

from igni_core.core.agent_user.lookup import AgentUserLookup
from igni_core.core.agent_user.schemas import AgentIdentity

logger = logging.getLogger(__name__)

_privileged: ContextVar[bool] = ContextVar("igni_privileged_spawn", default=False)


class AgentSpawnPolicy:
    """Installs and answers for the process-wide spawn policy."""

    #: The variable the image's launcher sets to the user's name.
    ENV: ClassVar[str] = "IGNI_AGENT_USER"
    _identity: ClassVar[AgentIdentity | None] = None
    _igni_home: ClassVar[str] = ""
    _original: ClassVar[type[subprocess.Popen[Any]] | None] = None

    @classmethod
    def from_environment(cls, etc: Path = Path("/etc")) -> AgentIdentity | None:
        """Install the policy when the launcher names a user this root process can drop to.

        Answers the identity, or ``None`` (and one warning when a user was named) when commands keep
        running as igni does.
        """
        name = os.environ.get(cls.ENV, "").strip()
        if not name:
            return None
        if os.geteuid() != 0:
            logger.warning("%s=%s but igni is not root: commands run as igni", cls.ENV, name)
            return None
        identity = AgentUserLookup(etc).find(name)
        if identity is None:
            logger.warning(
                "%s=%s but the image has no such unprivileged user: commands run as root",
                cls.ENV,
                name,
            )
            return None
        cls.install(identity)
        logger.info("commands run as %s (uid %d)", identity.name, identity.uid)
        return identity

    @classmethod
    def install(cls, identity: AgentIdentity) -> None:
        """Run every child not marked ``privileged()`` as ``identity`` from now on."""
        cls._identity = identity
        cls._igni_home = os.environ.get("HOME", "")
        if cls._original is None:
            cls._original = subprocess.Popen
            subprocess.Popen = _AgentPopen  # type: ignore[misc]

    @classmethod
    def uninstall(cls) -> None:
        """Back to igni's own identity for every child (tests)."""
        if cls._original is not None:
            subprocess.Popen = cls._original  # type: ignore[misc,assignment]
            cls._original = None
        cls._identity = None

    @classmethod
    def identity(cls) -> AgentIdentity | None:
        """The user children run as, or ``None`` when they run as igni."""
        return cls._identity

    @classmethod
    def applies(cls) -> bool:
        """Whether a child started here and now runs as the agent user."""
        return cls._identity is not None and not _privileged.get()

    @classmethod
    @contextlib.contextmanager
    def privileged(cls) -> Iterator[None]:
        """Children started inside run as igni itself: only for igni's own services, never a person's commands."""
        token = _privileged.set(True)
        try:
            yield
        finally:
            _privileged.reset(token)

    @classmethod
    def apply(cls, kwargs: dict[str, Any]) -> None:
        """Give ``Popen`` keyword arguments the agent user's ids, groups and environment."""
        identity = cls._identity
        if identity is None or _privileged.get():
            return
        if kwargs.get("user") is not None or kwargs.get("group") is not None:
            return  # the caller chose an identity itself
        kwargs["user"] = identity.uid
        kwargs["group"] = identity.gid
        kwargs["extra_groups"] = list(identity.groups)
        env = kwargs.get("env")
        kwargs["env"] = identity.child_env(os.environ if env is None else env, cls._igni_home)


_Base: type[subprocess.Popen[Any]] = subprocess.Popen


class _AgentPopen(_Base):  # type: ignore[valid-type,misc]
    """``subprocess.Popen`` with the policy applied to its keyword arguments."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        AgentSpawnPolicy.apply(kwargs)
        super().__init__(*args, **kwargs)
