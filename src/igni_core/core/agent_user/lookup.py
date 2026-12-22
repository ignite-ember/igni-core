"""Finding the image's unprivileged user."""

from __future__ import annotations

from pathlib import Path

from igni_core.core.agent_user.schemas import AgentIdentity


class AgentUserLookup:
    """Reads the user from the image's own ``passwd`` and ``group``: no NSS, nothing else is asked."""

    def __init__(self, etc: Path = Path("/etc")) -> None:
        self._etc = etc

    def find(self, name: str) -> AgentIdentity | None:
        """``name``'s identity, or ``None`` when the image has no such user or it is root."""
        try:
            passwd = (self._etc / "passwd").read_text(encoding="utf-8")
        except OSError:
            return None
        for line in passwd.splitlines():
            f = line.split(":")
            if len(f) < 7 or f[0] != name or not (f[2].isdigit() and f[3].isdigit()):
                continue
            uid, gid = int(f[2]), int(f[3])
            if uid == 0 or gid == 0:
                return None
            return AgentIdentity(
                name=name,
                uid=uid,
                gid=gid,
                groups=self._groups(name, gid),
                home=f[5],
                login_shell=f[6] or "/bin/sh",
            )
        return None

    def _groups(self, name: str, gid: int) -> tuple[int, ...]:
        groups = [gid]
        try:
            text = (self._etc / "group").read_text(encoding="utf-8")
        except OSError:
            return tuple(groups)
        for line in text.splitlines():
            f = line.split(":")
            if len(f) >= 4 and f[2].isdigit() and name in f[3].split(","):
                g = int(f[2])
                if g != 0 and g not in groups:
                    groups.append(g)
        return tuple(groups)
