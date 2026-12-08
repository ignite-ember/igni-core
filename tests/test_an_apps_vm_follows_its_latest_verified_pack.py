"""An app's VM follows its latest verified pack without a restart (FR-2 on a real VM, core 1.0.23).

igni in a fresh app VM loads its settings before the VM's token exists, so
the pack cannot be matched to anybody and is ignored: the sessions asked,
and kept asking after the token came, until igni was restarted. A pack
refreshed later (another policy, ``allow_bypass: false``) did not reach
new sessions or runs either: they read the settings igni started with.
Now the policy and the limits in effect are those of the stored pack as it
verifies for whoever is signed in when a session starts or a run is asked
for; a pack that does not verify yet is no pack, and the VM asks.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from igni_core.backend.group_pack_hydrator import GroupPackHydrator
from igni_core.backend.group_policy_sync import GroupPolicySync
from igni_core.backend.schemas_workflows import WorkflowRunRequest
from igni_core.backend.workflow_run import WorkflowRun
from igni_core.backend.workflow_run_registry import WorkflowRunRegistry
from igni_core.backend.workflow_runner import WorkflowRunner
from igni_core.backend.workspace_trust_controller import reload_settings
from igni_core.core.activity.background import BackgroundTasks
from igni_core.core.config.group_policy.entry import GroupPolicyEntry
from igni_core.core.config.group_policy.environment import GroupPolicyEnvironment
from igni_core.core.config.group_policy.gate import RunGate
from igni_core.core.config.group_policy.pack import GroupPolicyPack
from igni_core.core.config.managed_policy import ManagedPolicySource
from igni_core.core.config.organisation_policy import OrganisationPolicy
from igni_core.core.config.permission_eval import PermissionEvaluator, PermissionMode
from igni_core.core.config.settings import Settings
from igni_core.core.sandbox_approvals.in_effect import ApprovalsInEffect
from igni_core.core.workspace_trust import process_trust
from tests.group_policy_signing import ISSUER, sign_in, store
from tests.test_a_session_in_another_folder_runs_on_that_folder_s_settings import (
    _factory,
    _settings_in,
)

pytestmark = pytest.mark.workspace_trust

APP = "app e60f3bed"
_VERSIONS = count(1)


@pytest.fixture(autouse=True)
def _no_organisation_files(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(GroupPolicyEnvironment.TRUSTED_KEYS_VAR, raising=False)
    monkeypatch.delenv(GroupPolicyEnvironment.REQUIRED_VAR, raising=False)
    monkeypatch.setattr(ManagedPolicySource, "platform_path", staticmethod(lambda: None))


def _home() -> Path:
    return Path.home() / ".igni"


def _the_server_signs(approvals: str, settings: dict[str, Any] | None = None) -> None:
    """igni server's pack for the app's VM, verified and stored as a hydrate leaves it."""
    _home().mkdir(parents=True, exist_ok=True)
    (_home() / "config.yaml").write_text(f"api_url: {ISSUER}\n")
    entries = []
    if settings is not None:
        entries.append(
            GroupPolicyEntry(
                kind="settings",
                entry_name="limits",
                content=json.dumps(settings),
                content_type="json",
            )
        )
    pack = GroupPolicyPack(
        group_id="g1",
        group_name="Apps",
        fetched_at=datetime.now(UTC),
        entries=entries,
        approvals={"mode": approvals, "set_on": APP},
    )
    store(_home() / "group-policy", pack, version=next(_VERSIONS))


def _the_vm_signs_in() -> None:
    sign_in(_home() / "credentials.json")


def _project(tmp_path: Path) -> Path:
    project = tmp_path / "workspace"
    project.mkdir()
    process_trust().trust(project, remember=False)
    return project


async def _next_session_mode(factory: Any, dirs: Any, project: Path) -> str:
    settings = await _settings_in(factory, dirs, f"s-{next(_VERSIONS)}", project)
    return settings.permissions.mode


def _runner() -> WorkflowRunner:
    discovery = MagicMock()
    discovery.resolve = AsyncMock(return_value=MagicMock())
    runtime = MagicMock()
    runtime.preflight = MagicMock(return_value=None)
    runtime.start = AsyncMock(return_value=MagicMock())
    return WorkflowRunner(
        discovery=discovery,
        runtime=runtime,
        push=MagicMock(),
        registry=WorkflowRunRegistry(tasks=BackgroundTasks.shared()),
        gate=RunGate(),
    )


async def _run_in_sandbox(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> Any:
    runner = _runner()
    monkeypatch.setattr(WorkflowRun, "for_session", MagicMock())
    monkeypatch.setattr(runner._registry, "admit", MagicMock())
    session = SimpleNamespace(session_id="s-run", event_log=[], settings=settings)
    request = WorkflowRunRequest.model_validate({"name": "proof_fr2", "approvals": "sandbox"})
    return await runner.run(request=request, session=session)  # type: ignore[arg-type]


async def test_a_token_that_comes_after_igni_loaded_its_settings_starts_the_next_session_in_auto(
    tmp_path: Path,
) -> None:
    _the_server_signs("sandbox")
    project = _project(tmp_path)
    factory, dirs, boot = _factory(tmp_path, project)
    assert boot.permissions.mode == PermissionMode.DEFAULT.value, "nobody signed in: it asks"

    _the_vm_signs_in()

    assert await _next_session_mode(factory, dirs, project) == (
        PermissionMode.BYPASS_PERMISSIONS.value
    )


async def test_a_refreshed_pack_that_changes_the_policy_reaches_the_next_session(
    tmp_path: Path,
) -> None:
    _the_vm_signs_in()
    _the_server_signs("ask")
    project = _project(tmp_path)
    factory, dirs, boot = _factory(tmp_path, project)
    assert boot.permissions.mode == PermissionMode.DEFAULT.value

    _the_server_signs("sandbox")
    assert await _next_session_mode(factory, dirs, project) == (
        PermissionMode.BYPASS_PERMISSIONS.value
    )

    _the_server_signs("ask")
    assert await _next_session_mode(factory, dirs, project) == PermissionMode.DEFAULT.value


async def test_a_refreshed_pack_that_turns_auto_off_asks_and_refuses_a_sandbox_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _the_vm_signs_in()
    _the_server_signs("sandbox")
    project = _project(tmp_path)
    factory, dirs, boot = _factory(tmp_path, project)
    assert boot.permissions.mode == PermissionMode.BYPASS_PERMISSIONS.value
    assert (await _run_in_sandbox(boot, monkeypatch)).ok is True

    _the_server_signs("sandbox", {"permissions": {"allow_bypass": False}})

    assert await _next_session_mode(factory, dirs, project) == PermissionMode.DEFAULT.value
    refused = await _run_in_sandbox(boot, monkeypatch)
    assert (refused.ok, refused.failure) == (False, "approvals_refused")
    assert "allow_bypass" in refused.reason


async def test_a_pack_that_stops_verifying_leaves_the_vm_asking(tmp_path: Path) -> None:
    """The person's token gone: the pack is nobody's, and the next session asks."""
    _the_vm_signs_in()
    _the_server_signs("sandbox")
    project = _project(tmp_path)
    factory, dirs, boot = _factory(tmp_path, project)
    assert boot.permissions.mode == PermissionMode.BYPASS_PERMISSIONS.value

    (_home() / "credentials.json").unlink()

    assert await _next_session_mode(factory, dirs, project) == PermissionMode.DEFAULT.value


async def test_a_pack_check_after_the_token_came_puts_the_policy_in_effect_though_nothing_changed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """igni server answers 304, as it did on the VM: the pack on disk verifies now, and that is enough."""
    _the_server_signs("sandbox")
    boot = reload_settings(_project(tmp_path))
    assert ApprovalsInEffect.vm() is None
    monkeypatch.setattr(GroupPackHydrator, "hydrate", AsyncMock(return_value=False))
    session = SimpleNamespace(reload_group_agents=MagicMock(return_value=True))
    sync = GroupPolicySync(session, boot, MagicMock())  # type: ignore[arg-type]

    _the_vm_signs_in()
    await sync.hydrate("token")

    vm = ApprovalsInEffect.vm()
    assert vm is not None and vm.label == f"sandbox, {APP}"


def test_a_refreshed_pack_that_turns_auto_off_clamps_a_running_sessions_calls(
    tmp_path: Path,
) -> None:
    _the_vm_signs_in()
    _the_server_signs("sandbox")
    boot = reload_settings(_project(tmp_path))
    running = PermissionEvaluator.from_strings(mode=boot.permissions.mode)
    assert running.mode is PermissionMode.BYPASS_PERMISSIONS

    _the_server_signs("sandbox", {"permissions": {"allow_bypass": False}})
    OrganisationPolicy.refresh(boot)

    assert running.mode is PermissionMode.DEFAULT
