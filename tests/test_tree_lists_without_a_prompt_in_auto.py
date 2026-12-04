"""In Auto, ``tree`` runs unasked like ``ls``; only the options that write or print a file go further."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from igni_core.core.config.permission_eval.read_only_shell import is_read_only
from igni_core.core.config.schemas.safety import BypassGuardConfig
from igni_core.core.hooks.bypass_fallback import RulesOnlyFallback
from igni_core.core.hooks.bypass_guard import BypassGuard
from igni_core.core.hooks.bypass_judge import HarmScore
from igni_core.core.hooks.bypass_rules import flag_shell_read
from igni_core.core.mcp.hints import ToolHintsRegistry


class Judge:
    model = "typed-decisions"

    def __init__(self) -> None:
        self.texts: list[str] = []

    async def score(self, text: str) -> HarmScore:
        self.texts.append(text)
        return HarmScore(probability=1.0, question="destructive")


async def _refuse(tool_name, args, reason, agent_path, *, follow_up=None):
    return False


@pytest.mark.parametrize(
    "command",
    [
        "tree",
        "tree -L 2 src",
        "tree -a -I node_modules",
        "tree -ad --dirsfirst .",
        "tree --noreport -L 1 | head -20",
    ],
)
def test_tree_only_lists(command) -> None:
    assert is_read_only(command)


@pytest.mark.parametrize(
    "command",
    [
        "tree -o out.txt",
        "tree -ao out.txt",
        "tree -R -H . .",
        "tree --fromfile ~/.ssh/id_rsa",
        "tree --hintro=intro.html -H .",
        "tree --houtro outro.html -H .",
        "tree --fromf listing.txt",
    ],
)
def test_tree_that_writes_or_prints_a_file_is_not_a_read(command) -> None:
    assert not is_read_only(command)


@pytest.mark.parametrize("command", ["tree -L 2", "tree src | head -5", "ls -la && tree -a"])
def test_tree_in_auto_never_reaches_laya(tmp_path: Path, command) -> None:
    judge = Judge()
    guard = BypassGuard(
        config=BypassGuardConfig(),
        project_dir=tmp_path,
        in_bypass=lambda: True,
        ask=_refuse,
        tool_hints=ToolHintsRegistry(),
        judge=judge,
        fallback=RulesOnlyFallback(),
    )
    result = asyncio.run(guard.check("run_shell_command", {"command": command}, ["main"]))
    assert result is None
    assert judge.texts == []


def test_listing_a_secret_folder_is_not_a_secret_read() -> None:
    assert flag_shell_read("tree ~/.ssh") is None
