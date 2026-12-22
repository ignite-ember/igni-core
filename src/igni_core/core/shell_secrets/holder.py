"""The secrets this process holds, in memory only, and the masking of their values."""

from __future__ import annotations

import threading
from collections.abc import Iterable
from typing import Any, ClassVar

from agno.tools.function import ToolResult

from igni_core.core.shell_secrets.schemas import ShellSecret
from igni_core.core.shell_secrets.scope import SecretScope


class ShellSecrets:
    """The secrets the agents' shell commands get, and the mask over everything they print.

    Held for the process, never written: not into ``os.environ`` (every MCP,
    LSP and hook child would inherit them), the session, the logs or the audit.
    """

    #: Shorter values are not masked: replacing every "on" or "1" would garble output.
    MIN_MASKED = 4

    _lock: ClassVar[threading.Lock] = threading.Lock()
    _held: ClassVar[tuple[ShellSecret, ...]] = ()
    #: Values held for something other than the shell (an MCP server's headers), by owner.
    _also_masked: ClassVar[dict[str, tuple[tuple[str, str], ...]]] = {}

    @classmethod
    def replace(cls, secrets: list[ShellSecret]) -> None:
        """Hold ``secrets`` from now on, in place of what was held."""
        with cls._lock:
            cls._held = tuple(secrets)

    @classmethod
    def mask_also(cls, owner: str, labelled: dict[str, str]) -> None:
        """Mask ``labelled``'s values as ``[label]`` too, in place of what ``owner`` held."""
        with cls._lock:
            masked = dict(cls._also_masked)
            masked[owner] = tuple(labelled.items())
            cls._also_masked = masked

    @classmethod
    def unmask(cls, owner: str) -> None:
        """Stop masking what ``owner`` held."""
        with cls._lock:
            cls._also_masked = {k: v for k, v in cls._also_masked.items() if k != owner}

    @classmethod
    def names(cls) -> list[str]:
        return [secret.name for secret in cls._held]

    @classmethod
    def missing(cls, names: Iterable[str]) -> list[str]:
        """The names among ``names`` this VM does not hold, sorted."""
        held = set(cls.names())
        return sorted({name for name in names if name not in held})

    @classmethod
    def environment(cls) -> dict[str, str]:
        """The variables a shell command gets on top of igni's own: the run's declared ones, or all."""
        scope = SecretScope.current()
        return {
            secret.name: secret.value.get_secret_value()
            for secret in cls._held
            if scope is None or secret.name in scope
        }

    @classmethod
    def held_environment(cls) -> dict[str, str]:
        """Every held secret by name, whatever run asks: for igni's own use, never a shell's."""
        return {secret.name: secret.value.get_secret_value() for secret in cls._held}

    @classmethod
    def mask(cls, text: str) -> str:
        """``text`` with every held value replaced by its label, longest first."""
        pairs = [(s.value.get_secret_value(), f"[secret:{s.name}]") for s in cls._held]
        pairs += [
            (value, f"[{label}]") for held in cls._also_masked.values() for label, value in held
        ]
        for value, label in sorted(pairs, key=lambda pair: len(pair[0]), reverse=True):
            if len(value) >= cls.MIN_MASKED and value in text:
                text = text.replace(value, label)
        return text

    @classmethod
    def masked(cls, result: Any) -> Any:
        """A tool's result with held values masked: its text, or an MCP result's content."""
        if not cls._held and not cls._also_masked:
            return result
        if isinstance(result, str):
            return cls.mask(result)
        if isinstance(result, ToolResult) and isinstance(result.content, str):
            masked = cls.mask(result.content)
            if masked == result.content:
                return result
            return result.model_copy(update={"content": masked})
        return result


__all__ = ["ShellSecrets"]
