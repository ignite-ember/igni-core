"""igni server's notification stream, followed for its ``policy`` event alone."""

from __future__ import annotations

from igni_core.backend.group_policy_sync import GroupPolicySync
from igni_core.backend.igni_server_access import IgniServerAccess
from igni_core.backend.login_coordinator import LoginCoordinator
from igni_core.core.activity import background
from igni_core.notifications.stream import NotificationStreamFollower


class PolicyNudges:
    """Fetches the group pack the moment the server says the person's group or its mode changed.

    For the account-only backend, which holds no notification list: a
    reconnect fetches the pack too, since a change may have been missed
    while nobody was listening.
    """

    def __init__(self, follower: NotificationStreamFollower) -> None:
        self._follower = follower

    @classmethod
    def build(
        cls, *, access: IgniServerAccess, sync: GroupPolicySync, login: LoginCoordinator
    ) -> PolicyNudges:
        follower = NotificationStreamFollower(
            access.signed_in_server(),
            on_reconnect=sync.refresh_now,
            on_wake=lambda: None,
            on_policy=sync.refresh_now,
        )
        nudges = cls(follower)
        login.on_signed_in(nudges.schedule_signed_in)
        return nudges

    @property
    def follower(self) -> NotificationStreamFollower:
        return self._follower

    def start(self) -> None:
        self._follower.start()

    def schedule_signed_in(self) -> None:
        """Follow afresh as whoever signed in now."""
        background.start(self._follower.restart(), holder="group-policy", reason="a sign-in")

    async def stop(self) -> None:
        await self._follower.stop()
