"""``WorkspaceAccess`` — a VM profile's terminal and files, as igni server signed them."""

from __future__ import annotations

import logging

from pydantic import BaseModel, ConfigDict

logger = logging.getLogger(__name__)


class WorkspaceAccess(BaseModel):
    """What the people using a VM may open of it: a terminal, and its files."""

    model_config = ConfigDict(frozen=True)

    terminal: bool
    files: bool

    @classmethod
    def closed(cls) -> WorkspaceAccess:
        return cls(terminal=False, files=False)

    @classmethod
    def read(cls, value: object) -> WorkspaceAccess | None:
        """``value`` as signed: ``None`` when it was not given; only a literal ``true`` opens anything."""
        if value is None:
            return None
        if not isinstance(value, dict):
            logger.warning("group policy: workspace is not an object (%r); both stay closed", value)
            return cls.closed()
        return cls(
            terminal=value.get("terminal") is True,
            # A profile leaves files on unless it says otherwise.
            files=value.get("files", True) is True,
        )


__all__ = ["WorkspaceAccess"]
