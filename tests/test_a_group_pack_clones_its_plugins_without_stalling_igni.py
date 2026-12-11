"""A group pack's plugin clones run beside the event loop, one pack at a time, in order.

A fresh cloud VM clones its group's plugins when the first pack lands. Git
blocks for as long as the clone takes, so the clone must not run on the
event loop: while it does, igni answers nobody. The fake git here blocks
the way ``subprocess.run`` does; the cache, the installer and the files are real.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from igni_core.core.auth.schemas import SignedInSession
from igni_core.core.config.group_policy.answers import SignedAbsence
from igni_core.core.config.group_policy.cache import GroupPolicyCache
from igni_core.core.config.group_policy.entry import GroupPolicyEntry
from igni_core.core.config.group_policy.layout import GroupPolicyLayout
from igni_core.core.config.group_policy.pack import GroupPolicyPack
from igni_core.core.config.group_policy.refresher import (
    PackRefresher,
    RefreshResult,
    RefreshStatus,
)
from igni_core.core.config.group_policy.trust import PackTrust
from igni_core.core.config.group_policy.verifier import PackVerifier
from igni_core.core.plugins.installer import PluginInstaller
from tests.group_policy_signing import ISSUER, KEY, PERSON

TOKEN = "bearer-token"  # noqa: S105 — a test value, not a credential
PLUGIN_URL = "https://git.example.invalid/org/remote-tool.git"
CLONE_SECONDS = 0.6


class _SlowGit:
    """Clones by writing a plugin after blocking its thread, as ``git clone`` does."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.running = 0
        self.most_at_once = 0
        self.clones = 0

    def is_available(self) -> bool:
        return True

    def clone(self, url: str, dest: Path, *, ref: str | None = None) -> None:
        with self._lock:
            self.running += 1
            self.most_at_once = max(self.most_at_once, self.running)
        try:
            time.sleep(CLONE_SECONDS)
            (dest / ".claude-plugin").mkdir(parents=True)
            (dest / ".claude-plugin" / "plugin.json").write_text(
                json.dumps({"name": "remote-tool"})
            )
        finally:
            with self._lock:
                self.running -= 1
                self.clones += 1

    def checkout(self, repo: Path, ref: str) -> None:
        pass

    def current_sha(self, repo: Path) -> str:
        return "0" * 40


class _Fetcher:
    def __init__(self, answer) -> None:
        self.answer = answer

    async def __call__(self, token: str, etag: str | None):
        return self.answer


class _Heartbeat:
    """Ticks every 10 ms on the loop; the longest gap is how long the loop was held."""

    def __init__(self) -> None:
        self.longest_gap = 0.0

    async def run(self) -> None:
        last = time.monotonic()
        while True:
            await asyncio.sleep(0.01)
            now = time.monotonic()
            self.longest_gap = max(self.longest_gap, now - last)
            last = now


def _pack(*, etag: str = "etag-1") -> GroupPolicyPack:
    return GroupPolicyPack(
        group_id="g-1",
        group_name="Legal",
        fetched_at=datetime.now(timezone.utc),
        entries=[
            GroupPolicyEntry(
                kind="agents",
                entry_name="reviewer",
                content="body",
                content_type="markdown",
            ),
            GroupPolicyEntry(
                kind="plugins",
                entry_name="remote-tool",
                content="",
                content_type="yaml",
                source_url=PLUGIN_URL,
            ),
        ],
        etag=etag,
    )


def _verifier() -> PackVerifier:
    trust = PackTrust(api_url=ISSUER, session=SignedInSession(subject=PERSON))

    async def jwks():
        return KEY.key_set

    return PackVerifier(trust, jwks)


@pytest.fixture
def git() -> _SlowGit:
    return _SlowGit()


@pytest.fixture
def cache(tmp_path: Path, git: _SlowGit) -> GroupPolicyCache:
    installer = PluginInstaller(data_dir=tmp_path, git_client=git)  # type: ignore[arg-type]
    return GroupPolicyCache(GroupPolicyLayout(root=tmp_path / "group-policy"), installer)


def _installed(cache: GroupPolicyCache) -> Path:
    return cache.layout.root / "plugins" / "remote-tool"


@pytest.mark.parametrize("signed", [True, False], ids=["verified", "unverified"])
async def test_igni_keeps_answering_while_a_pack_clones_its_plugin(cache, git, signed):
    refresher = PackRefresher(cache, _verifier()) if signed else PackRefresher(cache)
    answer = KEY.signed(_pack()) if signed else _pack()
    heartbeat = _Heartbeat()
    beating = asyncio.create_task(heartbeat.run())
    await asyncio.sleep(0.05)  # the heartbeat is ticking before the refresh starts
    try:
        result = await refresher.refresh_if_stale(TOKEN, _Fetcher(answer), force=True)
        await asyncio.sleep(0.05)  # one more tick measures the gap the refresh left
    finally:
        beating.cancel()

    assert result == RefreshResult(status=RefreshStatus.applied)
    assert (_installed(cache) / ".claude-plugin" / "plugin.json").is_file()
    assert git.clones == 1
    assert heartbeat.longest_gap < CLONE_SECONDS / 2


async def test_a_pack_whose_caller_stopped_waiting_is_not_cloned_beside_the_next(cache, git):
    first = PackRefresher(cache, _verifier()).refresh_if_stale(
        TOKEN, _Fetcher(KEY.signed(_pack(etag="e-1"))), force=True
    )
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(first, timeout=CLONE_SECONDS / 4)

    second = await PackRefresher(cache, _verifier()).refresh_if_stale(
        TOKEN, _Fetcher(KEY.signed(_pack(etag="e-2"))), force=True
    )

    assert second == RefreshResult(status=RefreshStatus.applied)
    assert git.most_at_once == 1
    assert git.clones == 1
    assert (_installed(cache) / ".claude-plugin" / "plugin.json").is_file()


async def test_a_withdrawal_after_an_abandoned_clone_still_leaves_nothing_behind(cache, git):
    first = PackRefresher(cache, _verifier()).refresh_if_stale(
        TOKEN, _Fetcher(KEY.signed(_pack())), force=True
    )
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(first, timeout=CLONE_SECONDS / 4)

    absence = SignedAbsence(signed_pack=KEY.sign_absence(), etag="e-absent")
    result = await PackRefresher(cache, _verifier()).refresh_if_stale(
        TOKEN, _Fetcher(absence), force=True
    )

    assert result == RefreshResult(status=RefreshStatus.withdrawn)
    assert git.clones == 1
    assert not _installed(cache).exists()
    assert not (cache.layout.root / "agents" / "reviewer.md").exists()
    assert cache.meta.stored_etag() == "e-absent"


async def test_a_pack_write_leaves_no_thread_that_keeps_igni_running(cache):
    result = await PackRefresher(cache, _verifier()).refresh_if_stale(
        TOKEN, _Fetcher(KEY.signed(_pack())), force=True
    )

    assert result == RefreshResult(status=RefreshStatus.applied)
    assert [
        thread.name
        for thread in threading.enumerate()
        if thread is not threading.main_thread() and not thread.daemon
    ] == []


async def test_the_last_pack_stored_lands_even_when_every_caller_stopped_waiting(cache, git):
    first = PackRefresher(cache, _verifier()).refresh_if_stale(
        TOKEN, _Fetcher(KEY.signed(_pack())), force=True
    )
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(first, timeout=CLONE_SECONDS / 4)
    absence = SignedAbsence(signed_pack=KEY.sign_absence(), etag="e-absent")
    second = PackRefresher(cache, _verifier()).refresh_if_stale(
        TOKEN, _Fetcher(absence), force=True
    )
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(second, timeout=CLONE_SECONDS / 4)

    for _ in range(int(CLONE_SECONDS * 400)):
        if cache.meta.stored_etag() == "e-absent":
            break
        await asyncio.sleep(0.01)

    assert cache.meta.stored_etag() == "e-absent"
    assert git.clones == 1
    assert not _installed(cache).exists()
    assert not (cache.layout.root / "agents" / "reviewer.md").exists()


async def test_a_disk_error_while_withdrawing_still_reaches_the_caller(cache, monkeypatch):
    def fail() -> None:
        raise OSError("read-only file system")

    monkeypatch.setattr(cache, "clear_derived", fail)
    absence = SignedAbsence(signed_pack=KEY.sign_absence(), etag="e-absent")

    with pytest.raises(OSError, match="read-only file system"):
        await PackRefresher(cache, _verifier()).refresh_if_stale(
            TOKEN, _Fetcher(absence), force=True
        )


async def test_a_failed_write_nobody_waited_for_does_not_stop_the_next(cache, git, monkeypatch):
    first = PackRefresher(cache, _verifier()).refresh_if_stale(
        TOKEN, _Fetcher(KEY.signed(_pack())), force=True
    )
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(first, timeout=CLONE_SECONDS / 4)

    def fail() -> None:
        raise OSError("read-only file system")

    monkeypatch.setattr(cache, "clear_derived", fail)
    absence = SignedAbsence(signed_pack=KEY.sign_absence(), etag="e-absent")
    second = PackRefresher(cache, _verifier()).refresh_if_stale(
        TOKEN, _Fetcher(absence), force=True
    )
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(second, timeout=CLONE_SECONDS / 4)

    third = PackRefresher(cache, _verifier()).refresh_if_stale(
        TOKEN, _Fetcher(KEY.signed(_pack(etag="e-3"))), force=True
    )
    result = await asyncio.wait_for(third, timeout=CLONE_SECONDS * 10)

    assert result == RefreshResult(status=RefreshStatus.applied)
    assert cache.meta.stored_etag() == "e-3"
