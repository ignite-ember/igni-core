"""A fresh cloud VM runs its first step in its group's policy, not in Ask (ABB, 2026-12-11).

igni in a new app VM loads its settings before the VM has written its
token, so no pack verifies and the session starts in Ask. The first fetch
only began once the token came, and a step's own check gave up after
3 seconds, so the first turn's calls were decided in Ask: 77 calls asked
over 37 minutes with nobody there to answer.

Now a step in a VM that never had its policy waits for the token and the
first pack, bounded (``group_policy.first_pack_wait_seconds``), and only
then runs; past the bound it runs in Ask and says so. A VM with its pack
on disk, and igni on a person's computer, never wait.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from igni_core.backend.group_policy_sync import GroupPolicySync
from igni_core.core.config.group_policy.cache import GroupPolicyCache
from igni_core.core.config.group_policy.environment import GroupPolicyEnvironment
from igni_core.core.config.group_policy.layout import GroupPolicyLayout
from igni_core.core.config.group_policy.pack import GroupPolicyPack
from igni_core.core.config.managed_policy import ManagedPolicySource
from igni_core.core.config.settings import Settings
from igni_core.core.sandbox_approvals.enums import ApprovalsMode
from igni_core.core.sandbox_approvals.in_effect import ApprovalsInEffect
from tests.group_policy_signing import ISSUER, KEY, sign_in, store
from tests.session_factory import stub_project, stub_settings

APP = "app e60f3bed"


@pytest.fixture(autouse=True)
def _no_organisation_files(monkeypatch: pytest.MonkeyPatch):
    """No managed file, no pins from the environment, no policy left by another test."""
    monkeypatch.delenv(GroupPolicyEnvironment.TRUSTED_KEYS_VAR, raising=False)
    monkeypatch.delenv(GroupPolicyEnvironment.REQUIRED_VAR, raising=False)
    monkeypatch.setattr(ManagedPolicySource, "platform_path", staticmethod(lambda: None))
    ApprovalsInEffect.publish(None, None)
    yield
    ApprovalsInEffect.publish(None, None)


def _where(monkeypatch: pytest.MonkeyPatch, *, in_a_vm: bool) -> None:
    layer = MagicMock()
    layer.runs_on_the_persons_computer.return_value = not in_a_vm
    monkeypatch.setattr(
        "igni_core.backend.group_policy_sync.layers", MagicMock(current=lambda: layer)
    )


def _settings(tmp_path: Path, *, wait: float = 30.0) -> Settings:
    home = tmp_path / "home"
    settings = stub_settings(stub_project(tmp_path / "proj"), home=home)
    settings.api_url = ISSUER
    settings.storage.data_dir = str(home)
    settings.auth.credentials_file = str(home / "credentials.json")
    settings.group_policy.first_pack_wait_seconds = wait
    return settings


def _pack() -> GroupPolicyPack:
    return GroupPolicyPack(
        group_id="g1",
        group_name="Apps",
        fetched_at=datetime.now(UTC),
        entries=[],
        approvals={"mode": "sandbox", "set_on": APP},
    )


def _portal(*, delay: float = 0.0, pack: object | None = None) -> SimpleNamespace:
    """igni server as the VM reaches it: the pack, signed, after ``delay`` seconds."""

    async def fetch_group_pack(_token: str, _etag: str | None = None) -> object:
        await asyncio.sleep(delay)
        return pack if pack is not None else KEY.signed(_pack())

    return SimpleNamespace(
        fetch_group_pack=AsyncMock(side_effect=fetch_group_pack),
        fetch_jwks=AsyncMock(return_value=KEY.key_set),
        fetch_shell_secrets=AsyncMock(return_value=[]),
    )


def _session() -> SimpleNamespace:
    """A session that loaded before the VM's token existed."""
    return SimpleNamespace(
        cloud_auth=SimpleNamespace(access_token=None),
        reload_group_agents=MagicMock(return_value=True),
    )


def _in_effect() -> ApprovalsMode | None:
    vm = ApprovalsInEffect.vm()
    return vm.mode if vm is not None else None


def _write_token_after(seconds: float, settings: Settings) -> asyncio.Task:
    async def later() -> None:
        await asyncio.sleep(seconds)
        sign_in(Path(settings.auth.credentials_file))

    return asyncio.ensure_future(later())


async def test_the_first_step_waits_for_the_token_and_the_pack_and_runs_in_auto(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _where(monkeypatch, in_a_vm=True)
    settings = _settings(tmp_path)
    portal = _portal(delay=0.3)
    sync = GroupPolicySync(_session(), settings, portal)  # type: ignore[arg-type]
    token = _write_token_after(0.4, settings)

    await sync.revalidate_for_step()
    await token

    assert _in_effect() is ApprovalsMode.SANDBOX, "the step's calls are decided in Auto"
    assert portal.fetch_group_pack.await_count == 1, (
        "the step does not ask again for what just came"
    )


async def test_a_slow_first_fetch_holds_the_step_past_the_steps_own_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _where(monkeypatch, in_a_vm=True)
    settings = _settings(tmp_path)
    token = sign_in(Path(settings.auth.credentials_file))
    session = _session()
    session.cloud_auth.access_token = token
    portal = _portal(delay=0.6)
    sync = GroupPolicySync(session, settings, portal)  # type: ignore[arg-type]
    sync.STEP_TIMEOUT = 0.2
    # The token came: the sign-in starts the first fetch in the background.
    sync.start()
    await asyncio.sleep(0)

    try:
        await sync.revalidate_for_step()
    finally:
        sync.stop_polling()

    assert _in_effect() is ApprovalsMode.SANDBOX
    assert portal.fetch_group_pack.await_count == 1, "the step waits on that fetch, not a second"


async def test_a_vm_with_its_pack_on_disk_starts_in_it_without_asking_the_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A restart, or a resume: the token is on disk, the pack beside it verifies."""
    _where(monkeypatch, in_a_vm=True)
    settings = _settings(tmp_path)
    sign_in(Path(settings.auth.credentials_file))
    store(GroupPolicyLayout.for_data_dir(settings.storage.data_dir).root, _pack())
    portal = _portal(delay=60)
    sync = GroupPolicySync(_session(), settings, portal)  # type: ignore[arg-type]

    started = time.perf_counter()
    await sync.revalidate_for_step()

    assert time.perf_counter() - started < 1.0
    assert _in_effect() is ApprovalsMode.SANDBOX
    portal.fetch_group_pack.assert_not_awaited()


async def test_a_server_that_never_answers_lets_the_step_run_in_ask_after_the_bound_and_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _where(monkeypatch, in_a_vm=True)
    settings = _settings(tmp_path, wait=0.5)
    sign_in(Path(settings.auth.credentials_file))
    portal = _portal()
    portal.fetch_group_pack = AsyncMock(return_value=None)
    sync = GroupPolicySync(_session(), settings, portal)  # type: ignore[arg-type]
    sync.FIRST_PACK_RETRY_SECONDS = 0.05

    with caplog.at_level(logging.ERROR, logger="igni_core.backend.group_policy_sync"):
        started = time.perf_counter()
        await sync.revalidate_for_step()
        first = time.perf_counter() - started

    assert 0.5 <= first < 3.0
    assert _in_effect() is None, "nothing verified: Ask, as before"
    assert portal.fetch_group_pack.await_count >= 2, "asked again within the bound"
    assert "no group policy from igni server after" in caplog.text

    started = time.perf_counter()
    await sync.revalidate_for_step()
    assert time.perf_counter() - started < 0.4, "the wait is the VM's first, not every step's"


async def test_steps_that_start_together_wait_once_and_all_run_in_the_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _where(monkeypatch, in_a_vm=True)
    settings = _settings(tmp_path)
    sync = GroupPolicySync(_session(), settings, _portal(delay=0.1))  # type: ignore[arg-type]
    token = _write_token_after(0.3, settings)

    seen: list[ApprovalsMode | None] = []

    async def step() -> None:
        await sync.revalidate_for_step()
        seen.append(_in_effect())

    await asyncio.gather(step(), step(), step())
    await token

    assert seen == [ApprovalsMode.SANDBOX] * 3


async def test_the_policy_is_in_effect_before_the_packs_plugins_are_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A git clone blocks; the policy must not wait for it."""
    _where(monkeypatch, in_a_vm=True)
    settings = _settings(tmp_path)
    token = sign_in(Path(settings.auth.credentials_file))
    at_install: list[ApprovalsMode | None] = []
    materialize = GroupPolicyCache.materialize

    def installing(cache: GroupPolicyCache, pack: GroupPolicyPack, **kwargs: object) -> object:
        at_install.append(_in_effect())
        return materialize(cache, pack, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(GroupPolicyCache, "materialize", installing)
    sync = GroupPolicySync(_session(), settings, _portal())  # type: ignore[arg-type]

    await sync.hydrate(token)

    assert at_install == [ApprovalsMode.SANDBOX]


async def test_a_slow_secrets_answer_does_not_hold_back_a_new_dialogues_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _where(monkeypatch, in_a_vm=True)

    async def never(_token: str) -> None:
        await asyncio.sleep(60)

    portal = SimpleNamespace(fetch_shell_secrets=AsyncMock(side_effect=never))
    sync = GroupPolicySync(
        SimpleNamespace(cloud_auth=SimpleNamespace(access_token="t")),  # type: ignore[arg-type]
        MagicMock(),
        portal,  # type: ignore[arg-type]
    )
    sync._hydrator = MagicMock(hydrate=AsyncMock(return_value=False), portal=portal)
    sync.NEW_DIALOGUE_TIMEOUT = 0.2

    outcome = await sync.revalidate_for_new_dialogue()

    assert outcome.error is not None, "the secrets did not answer in time"
    sync._hydrator.hydrate.assert_awaited_once()


async def test_a_step_on_a_persons_computer_never_waits_for_a_pack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _where(monkeypatch, in_a_vm=False)
    settings = _settings(tmp_path)
    portal = _portal()
    sync = GroupPolicySync(_session(), settings, portal)  # type: ignore[arg-type]

    started = time.perf_counter()
    await sync.revalidate_for_step()

    assert time.perf_counter() - started < 0.2
    portal.fetch_group_pack.assert_not_awaited()


async def test_a_vm_with_no_server_set_never_waits_for_a_pack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _where(monkeypatch, in_a_vm=True)
    settings = _settings(tmp_path)
    settings.api_url = ""
    sign_in(Path(settings.auth.credentials_file))
    portal = _portal()
    sync = GroupPolicySync(_session(), settings, portal)  # type: ignore[arg-type]

    started = time.perf_counter()
    await sync.revalidate_for_step()

    assert time.perf_counter() - started < 0.2, "no pack can come with nobody to ask"
    portal.fetch_group_pack.assert_not_awaited()
    assert _in_effect() is None
