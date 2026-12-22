"""An MCP server's headers with their ``${secret:NAME}`` and ``${env:NAME}`` filled in."""

from __future__ import annotations

import os
import re

from pydantic import BaseModel, Field

from igni_core.core.shell_secrets.holder import ShellSecrets

#: ``${secret:NAME}`` or ``${env:NAME}`` inside a header value.
_PLACEHOLDER = re.compile(r"\$\{(secret|env):([A-Za-z_][A-Za-z0-9_.-]*)\}")


class ResolvedHeaders(BaseModel):
    """The headers to send, and the placeholders nothing could fill."""

    values: dict[str, str] = Field(default_factory=dict, repr=False)
    missing: list[str] = Field(default_factory=list)

    @property
    def refusal(self) -> str:
        """Why the server cannot connect, or ``""``."""
        if not self.missing:
            return ""
        return "its headers name what igni does not hold: " + ", ".join(self.missing)

    @classmethod
    def of(cls, headers: dict[str, str]) -> ResolvedHeaders:
        """``headers`` filled from the held secrets and igni's environment."""
        # The whole held set: a connection is the process's, not the run's that opened it.
        held = ShellSecrets.held_environment()
        missing: list[str] = []

        def fill(match: re.Match[str]) -> str:
            kind, name = match.group(1), match.group(2)
            value = held.get(name) if kind == "secret" else os.environ.get(name)
            if value is None:
                missing.append(f"${{{kind}:{name}}}")
                return ""
            return value

        values = {name: _PLACEHOLDER.sub(fill, value) for name, value in headers.items()}
        return cls(values=values, missing=sorted(set(missing)))


__all__ = ["ResolvedHeaders"]
