"""A permission mode the organisation's policy does not allow."""

from __future__ import annotations


class ModeRefusedError(ValueError):
    """The mode asked for is refused by managed settings, group policy or ``allow_bypass``."""


__all__ = ["ModeRefusedError"]
