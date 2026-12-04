"""A workflow the session's group ships is listed and can be run.

The pack puts a group's workflows in ``<data_dir>/group-policy/workflows``,
and the workflow layers name that folder as layer 2; but the runner was
built without it, so ``list_workflows`` returned nothing and
``run_workflow`` could not find the file (the ABB QA pilot linked the file
into ``~/.igni/workflows`` by hand in every VM). The runner now reads the
group's folder, on every look, so a pack that arrives later is seen too.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from igni_core.backend.rpc_router import RpcRouter
from igni_core.core.config.group_policy.gate import RunGate
from igni_core.core.config.group_policy.layout import GroupPolicyLayout
from igni_core.core.tools.process_supervisor import ProcessSupervisor
from igni_core.protocol.rpc import RpcMethod

_WORKFLOW = (
    "export const meta = {name: 'qa-ticket-check', description: 'ticket to verdict'}\nreturn 'ok'\n"
)


def _table(project_dir: Path, layout: GroupPolicyLayout) -> dict:
    project_dir.mkdir(exist_ok=True)
    session = MagicMock()
    session.group_policy = layout
    backend = SimpleNamespace(
        project_dir=project_dir, session=session, supervisor=ProcessSupervisor(), gate=RunGate()
    )
    return RpcRouter(backend=backend, login=MagicMock(), push=MagicMock()).build_table()


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    return home


async def test_the_groups_workflow_is_listed(tmp_path: Path, home: Path) -> None:
    layout = GroupPolicyLayout(root=tmp_path / "group-policy")
    shipped = layout.dir_for("workflows")
    shipped.mkdir(parents=True)
    (shipped / "qa-ticket-check.mjs").write_text(_WORKFLOW, encoding="utf-8")

    listed = await _table(tmp_path / "project", layout)[RpcMethod.LIST_WORKFLOWS]({})

    assert [item.name for item in listed] == ["qa-ticket-check"]


async def test_a_pack_that_arrives_after_the_session_started_is_seen(
    tmp_path: Path, home: Path
) -> None:
    layout = GroupPolicyLayout(root=tmp_path / "group-policy")
    table = _table(tmp_path / "project", layout)
    assert await table[RpcMethod.LIST_WORKFLOWS]({}) == []

    shipped = layout.dir_for("workflows")
    shipped.mkdir(parents=True)
    (shipped / "qa-ticket-check.mjs").write_text(_WORKFLOW, encoding="utf-8")

    assert [w.name for w in await table[RpcMethod.LIST_WORKFLOWS]({})] == ["qa-ticket-check"]
