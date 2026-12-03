"""igni server's ``policy`` event fetches the group pack at once; it is not news for the list.

An org admin who moves a person to another group, or changes their
group's mode, makes igni server send ``event: policy`` down that person's
notification stream. The host answers by fetching the pack again, forced,
so the desktop shell sees the new mode within its next read of the pack.
The full backend hears it through the notification center; the
account-only backend, which runs nothing while igni runs in the cloud,
follows the stream for this event alone.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from igni_core.backend.group_policy_sync import GroupPolicySync
from igni_core.backend.login_coordinator import LoginCoordinator
from igni_core.backend.policy_nudges import PolicyNudges
from igni_core.notifications.center import NotificationCenter
from igni_core.notifications.local_store import LocalNotificationStore
from igni_core.notifications.stream import Backoff, NotificationStreamFollower
from tests.notification_helpers import (
    FakeNotificationServer,
    RecordingSleep,
    server_row,
    settle,
    signed_in,
)

LIST = "/v1/notifications"
POLICY = "event: policy\ndata: 1\n\n"


class Calls:
    """Counts the calls of each callback a follower is given."""

    def __init__(self) -> None:
        self.wakes = 0
        self.policies = 0
        self.reconnects = 0

    def wake(self) -> None:
        self.wakes += 1

    def policy(self) -> None:
        self.policies += 1

    def reconnect(self) -> None:
        self.reconnects += 1


def _follower(server: FakeNotificationServer, calls: Calls, sleep: RecordingSleep):
    return NotificationStreamFollower(
        signed_in(),
        on_reconnect=calls.reconnect,
        on_wake=calls.wake,
        on_policy=calls.policy,
        transport=server.transport,
        backoff=Backoff(base=1.0, ceiling=8.0, rng=lambda: 0.5),
        sleep=sleep,
    )


def _sync(tmp_path: Path) -> GroupPolicySync:
    settings = SimpleNamespace(
        api_url="https://api.example.invalid",
        storage=SimpleNamespace(data_dir=str(tmp_path)),
        group_policy=SimpleNamespace(poll_seconds=0),
    )
    return GroupPolicySync(
        session=MagicMock(cloud_auth=MagicMock(access_token="t")),
        settings=settings,
        portal=MagicMock(),
    )


class TestTheFollower:
    async def test_a_policy_event_goes_to_on_policy_and_not_to_on_wake(self):
        server, calls, sleep = FakeNotificationServer(), Calls(), RecordingSleep()
        follower = _follower(server, calls, sleep)
        follower.start()
        try:
            await server.wait_connected()
            await server.send(POLICY)
            await settle()
        finally:
            await follower.stop()

        assert (calls.policies, calls.wakes) == (1, 0)

    async def test_a_policy_event_at_the_connect_cursor_is_not_dropped(self):
        """The cursor rule drops the opening frame's repeat; a policy event is never that frame."""
        server, calls, sleep = FakeNotificationServer(), Calls(), RecordingSleep()
        follower = _follower(server, calls, sleep)
        follower.start()
        try:
            await server.wait_connected()
            await server.send("event: policy\nid: \ndata: 1\n\n")
            await settle()
        finally:
            await follower.stop()

        assert calls.policies == 1

    async def test_a_policy_event_keeps_the_cursor(self):
        server, calls, sleep = FakeNotificationServer(), Calls(), RecordingSleep()
        follower = _follower(server, calls, sleep)
        follower.start()
        try:
            await server.wait_connected()
            await server.wake("c7")
            await server.send(POLICY)
            await settle()
        finally:
            await follower.stop()

        assert follower.cursor == "c7"
        assert (calls.wakes, calls.policies) == (1, 1)

    async def test_without_on_policy_a_policy_event_is_ignored(self):
        server, calls, sleep = FakeNotificationServer(), Calls(), RecordingSleep()
        follower = NotificationStreamFollower(
            signed_in(),
            on_reconnect=calls.reconnect,
            on_wake=calls.wake,
            transport=server.transport,
            sleep=sleep,
        )
        follower.start()
        try:
            await server.wait_connected()
            await server.send(POLICY)
            await settle()
        finally:
            await follower.stop()

        assert calls.wakes == 0


class TestTheNotificationCenter:
    async def test_a_policy_event_fetches_the_pack_and_does_not_read_the_list(self, tmp_path):
        server = FakeNotificationServer([server_row("n1")])
        policies: list[str] = []
        center = NotificationCenter(
            server=signed_in(),
            local=LocalNotificationStore(tmp_path / "notifications.db"),
            announce=lambda change: None,
            on_policy=lambda: policies.append("policy"),
            transport=server.transport,
            sleep=RecordingSleep(),
        )
        center.start()
        try:
            await server.wait_connected()
            await settle()
            reads = server.calls(LIST)

            await server.send(POLICY)
            await settle()
        finally:
            await center.stop()

        assert policies == ["policy"]
        assert server.calls(LIST) == reads


class TestTheSync:
    async def test_refresh_now_fetches_the_pack_forced(self, tmp_path):
        sync = _sync(tmp_path)
        seen: list[tuple[str, bool]] = []

        async def hydrate(token: str, *, force: bool = False) -> bool:
            seen.append((token, force))
            return True

        sync.hydrate = hydrate  # type: ignore[method-assign]
        sync.refresh_now()
        await settle()

        assert seen == [("t", True)]

    async def test_refresh_now_without_a_sign_in_asks_nothing(self, tmp_path):
        sync = _sync(tmp_path)
        sync._session.cloud_auth.access_token = ""
        seen: list[str] = []

        async def hydrate(token: str, *, force: bool = False) -> bool:
            seen.append(token)
            return True

        sync.hydrate = hydrate  # type: ignore[method-assign]
        sync.refresh_now()
        await settle()

        assert seen == []


class TestTheAccountOnlyBackend:
    async def test_it_fetches_the_pack_on_a_policy_event_and_on_reconnect(
        self, tmp_path, monkeypatch
    ):
        server = FakeNotificationServer()
        sleep = RecordingSleep()
        sync = _sync(tmp_path)
        refreshes: list[str] = []
        monkeypatch.setattr(sync, "refresh_now", lambda: refreshes.append("refresh"))
        access = MagicMock()
        access.signed_in_server.return_value = signed_in()
        login = LoginCoordinator(backend=MagicMock(), push_bridge=MagicMock())
        real_follower = NotificationStreamFollower.__init__

        def with_fakes(self, server_, **kwargs):
            real_follower(self, server_, transport=server.transport, sleep=sleep, **kwargs)

        monkeypatch.setattr(NotificationStreamFollower, "__init__", with_fakes)
        nudges = PolicyNudges.build(access=access, sync=sync, login=login)
        nudges.start()
        try:
            await server.wait_connected()
            await server.wake("")
            await server.send(POLICY)
            await settle()
            assert refreshes == ["refresh"], "a policy event fetches the pack; a list wake does not"

            await server.end()
            await settle()
            sleep.release()
            await server.wait_connections(2)
            await settle()
            assert refreshes == ["refresh", "refresh"], "a reconnect fetches the pack too"
        finally:
            await nudges.stop()

    async def test_a_sign_in_follows_afresh(self, tmp_path, monkeypatch):
        sync = _sync(tmp_path)
        access = MagicMock()
        access.signed_in_server.return_value = signed_in()
        login = LoginCoordinator(backend=MagicMock(), push_bridge=MagicMock())
        nudges = PolicyNudges.build(access=access, sync=sync, login=login)
        restarted = asyncio.Event()

        async def restart() -> None:
            restarted.set()

        monkeypatch.setattr(nudges.follower, "restart", restart)
        login.notify_signed_in()

        await asyncio.wait_for(restarted.wait(), 2)
