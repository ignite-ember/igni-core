"""The secret names a host call gives a run, read as the backend takes them."""

from __future__ import annotations

from igni_core.extensions.host.errors import HostModelError
from igni_core.extensions.host.spec import ErrorCode


def secret_names(raw: object) -> list[str] | None:
    """The names ``raw`` lists, or ``None`` when the call gives none."""
    if raw is None:
        return None
    if not isinstance(raw, list) or not all(isinstance(name, str) for name in raw):
        raise HostModelError(ErrorCode.INVALID, "secrets is a list of secret names")
    return list(raw)


__all__ = ["secret_names"]
