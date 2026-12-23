"""Who a cloud VM's commands run as."""

from __future__ import annotations

from collections.abc import Mapping
from typing import ClassVar

from pydantic import BaseModel, ConfigDict


class AgentIdentity(BaseModel):
    """The image's unprivileged user, as its ``passwd`` and ``group`` name it."""

    model_config = ConfigDict(frozen=True)

    #: Its name (``igni-agent`` in Fleet's image).
    name: str
    #: Its user id; never 0.
    uid: int
    #: Its primary group id; never 0.
    gid: int
    #: Its supplementary groups, the primary one included.
    groups: tuple[int, ...]
    #: Its home directory.
    home: str
    #: Its login shell.
    login_shell: str

    #: What the image puts first on this user's PATH: its command wrappers (``apt-get``, ``sudo``).
    WRAPPERS: ClassVar[str] = "/usr/lib/igni/agent-bin"

    def child_env(self, env: Mapping[str, str], igni_home: str) -> dict[str, str]:
        """``env`` as a command of this user should get it.

        Its home and name replace igni's (a caller's own ``HOME`` elsewhere is kept), its wrappers and
        ``~/.local/bin`` lead the PATH, and npm installs globally into its home.
        """
        out = dict(env)
        if out.get("HOME") in (None, "", igni_home):
            out["HOME"] = self.home
        out["USER"] = self.name
        out["LOGNAME"] = self.name
        lead = [self.WRAPPERS, f"{self.home}/.local/bin"]
        rest = [p for p in out.get("PATH", "").split(":") if p and p not in lead]
        out["PATH"] = ":".join(lead + rest)
        out.setdefault("NPM_CONFIG_PREFIX", f"{self.home}/.local")
        return out
