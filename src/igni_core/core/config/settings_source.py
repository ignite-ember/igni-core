"""``SettingsSource`` — what a ``Settings`` was merged from, so the same merge can run again."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict

from igni_core.core.config.cli_overrides import CliOverrides

if TYPE_CHECKING:
    from igni_core.core.config.group_policy.pack import GroupPolicyPack


class SettingsSource(BaseModel):
    """What one settings load was given, recorded on its result.

    A group pack that lands later is merged by the same load: without the
    command line's flags it would drop what ``--strict`` or ``--no-web``
    tightened.
    """

    model_config = ConfigDict(frozen=True)

    project_dir: Path | None = None
    cli_overrides: CliOverrides | None = None
    #: The group's ``settings`` entries that were merged, as canonical JSON.
    group: str = "{}"

    @staticmethod
    def group_of(pack: GroupPolicyPack | None) -> str:
        """``pack``'s settings as :attr:`group` holds them; no pack has none."""
        return json.dumps(pack.to_settings_dict() if pack is not None else {}, sort_keys=True)


__all__ = ["SettingsSource"]
