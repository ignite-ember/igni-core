"""Keeps the on-disk group-policy pack in step with igni server.

:class:`GroupPolicySync` owns the three moments a session asks the
server about its group: once at start (:meth:`GroupPolicySync.start`),
on a timer (:meth:`start_polling`), when a new dialogue opens
(:meth:`revalidate_for_new_dialogue`), and before every agentic step
(:meth:`revalidate_for_step`). Sign-in asks too, through
:meth:`hydrate`, which every one of those funnels into.

It used to live inside ``AuthController``, which is why the comments in
``core/config/group_policy/`` still talk about the fetch happening at
sign-in: it does, but signing in is one caller among four.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from igni_core.backend.group_pack_hydrator import GroupPackHydrator
from igni_core.core.activity import background
from igni_core.core.auth.portal_client import PortalClient
from igni_core.core.config.group_policy.policy_settings import PolicySettingsLoader
from igni_core.core.config.group_policy.revalidation import PolicyRevalidation
from igni_core.core.config.organisation_policy import OrganisationPolicy
from igni_core.core.layer import layers
from igni_core.core.observability import OtelRuntime
from igni_core.core.shell_secrets.holder import ShellSecrets

if TYPE_CHECKING:
    from igni_core.backend.sign_in_holder import SignInHolder
    from igni_core.core.config.settings import Settings

logger = logging.getLogger(__name__)


class GroupPolicySync:
    """Keeps one session's group pack fresh.

    Holds the poll task — the only state — and reads everything else off
    the injected collaborators: the stored token off ``session``, the
    poll interval off ``settings``. The fetch itself is a
    :class:`GroupPackHydrator` over ``portal``, the client the auth
    controller signs in through; when the user picks another server,
    :meth:`use_portal` points it at the new one.
    """

    #: How long a new dialogue waits for the server before giving up and
    #: using the cached pack. Short on purpose: the point of the on-disk
    #: cache is that a session starts without the portal, and blocking
    #: startup on a slow network would undo it.
    NEW_DIALOGUE_TIMEOUT = 3.0
    #: The same bound for the check before an agentic step.
    STEP_TIMEOUT = 3.0

    def __init__(self, session: SignInHolder, settings: Settings, portal: PortalClient) -> None:
        self._session = session
        self._settings = settings
        self._hydrator = GroupPackHydrator(settings, portal)
        #: The periodic re-check, if one is running.
        self._poll_task: asyncio.Task | None = None
        #: A pack landed that the session could not load; tried again on every look until it loads.
        self._reload_owed = False

    def use_portal(self, portal: PortalClient) -> None:
        """Ask ``portal`` from now on — the user chose another server."""
        self._hydrator.use_portal(portal)

    def start(self) -> None:
        """Refresh from a stored token and start the timer, if there is a loop.

        Fire-and-forget — start-up does not block on the fetch; a failed
        cold start just means the next one retries. Without a running
        loop (a bare CLI utility) there is nothing to schedule on, so
        this does nothing.
        """
        if self._session.cloud_auth.access_token:
            self.refresh_now()
            self.start_polling()

    def refresh_now(self) -> None:
        """Fetch the pack now, in the background, with the stored token; nothing without one or a loop."""
        token = self._session.cloud_auth.access_token
        if not token:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        background.start(
            self.hydrate(token, force=True),
            holder="group-policy",
            reason="reading the group's policy",
            loop=loop,
        )

    def start_polling(self) -> None:
        """Re-check the group on a timer, if the deployment wants one.

        A session used to learn its group once, at start: an admin who
        moved somebody at nine reached a session opened at eight only
        when it was restarted. Now it asks again every
        ``settings.group_policy.poll_seconds``, and the ask is cheap —
        the server answers 304 with no body when nothing has changed,
        so the usual cost of a poll is a round trip and a hash
        comparison.

        Zero turns it off, for a deployment that would rather its
        machines only check at startup.
        """
        interval = self._settings.group_policy.poll_seconds
        if interval <= 0 or self._poll_task is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._poll_task = background.daemon(
            self._poll(interval), name="group-policy-poll", loop=loop
        )

    def stop_polling(self) -> None:
        """Cancel the timer. Idempotent; safe on a loop that has gone."""
        if self._poll_task is not None:
            self._poll_task.cancel()
            self._poll_task = None

    @property
    def polling(self) -> bool:
        """Whether the timer is running."""
        return self._poll_task is not None

    async def _poll(self, interval: int) -> None:
        """Ask again, forever, until cancelled.

        It asks whatever the cache's age. The 5-minute age check is
        there to keep a CLI invocation quiet; a poll that leaves it on
        skips its ask whenever a new dialogue or a step stamped the
        cache after this timer was set, so a change waits two intervals
        instead of one.

        Every failure mode here is a reason to keep going rather than
        stop: a server restart, a laptop asleep, a token that expired
        and will be replaced by the next login. A polling loop that
        dies on the first error is worse than none, because nothing
        says it stopped.
        """
        while True:
            try:
                await asyncio.sleep(interval)
                token = self._session.cloud_auth.access_token
                if token:
                    await self.hydrate(token, force=True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — the loop outlives its errors
                logger.debug("group-policy poll failed: %s", exc)

    @staticmethod
    def _follow_telemetry() -> None:
        """Export to the collector the pack that just landed names (``telemetry.otlp``), or stop if it names none."""
        try:
            OtelRuntime.follow(PolicySettingsLoader().load())
        except Exception as exc:  # noqa: BLE001 — a session outlives a telemetry setting it could not apply
            logger.warning("group-policy: could not apply the group's telemetry settings: %s", exc)

    async def _refresh_shell_secrets(self, token: str) -> None:
        """Hold the secrets igni server gives this VM's agents; on a person's computer there are none.

        Asked with the pack, so a secret an admin sets reaches the next
        new dialogue and every poll; a failed ask keeps what is held.
        """
        if layers.current().runs_on_the_persons_computer():
            return
        secrets = await self._hydrator.portal.fetch_shell_secrets(token)
        if secrets is not None:
            ShellSecrets.replace(secrets)

    async def revalidate_for_new_dialogue(self) -> PolicyRevalidation:
        """Ask the server whether the group changed, bounded by a timeout.

        A new dialogue is the moment somebody should pick up an admin's
        change, and it is rare enough to afford a round trip — unlike a
        CLI invocation, which is what the 5-minute age check exists to
        keep quiet. The ETag makes an unchanged pack a 304, so the usual
        cost is one small request.

        **Bounded on purpose.** A session that will not start because
        the portal is slow is a worse failure than one running a
        five-minute-old pack: the on-disk cache exists so sessions work
        offline, and this must not undo that. On timeout or failure the
        cached pack stands and the background poller catches up.

        **The failure is a value.** The portal being unreachable is an
        expected failure, so it comes back in the result — the caller
        reads it and carries on — rather than as an exception every
        caller has to catch. Nothing here raises for it.
        """
        token = self._session.cloud_auth.access_token
        if not token:
            return PolicyRevalidation()
        try:
            changed = await asyncio.wait_for(
                self.hydrate(token, force=True), timeout=self.NEW_DIALOGUE_TIMEOUT
            )
        except asyncio.TimeoutError:
            return PolicyRevalidation(
                error=f"the server did not answer within {self.NEW_DIALOGUE_TIMEOUT}s"
            )
        except Exception as exc:  # noqa: BLE001 — a session that starts outranks the update
            return PolicyRevalidation(error=str(exc))
        return PolicyRevalidation(changed=changed)

    async def revalidate_for_step(self) -> PolicyRevalidation:
        """Ask the server whether the group changed: one conditional request, bounded, and the failure is a value."""
        token = self._session.cloud_auth.access_token
        if not token:
            return PolicyRevalidation()
        try:
            changed = await asyncio.wait_for(
                self.hydrate(token, force=True, with_secrets=False), timeout=self.STEP_TIMEOUT
            )
        except asyncio.TimeoutError:
            return PolicyRevalidation(
                error=f"the server did not answer within {self.STEP_TIMEOUT}s"
            )
        except Exception as exc:  # noqa: BLE001 — a step that starts outranks the update
            return PolicyRevalidation(error=str(exc))
        return PolicyRevalidation(changed=changed)

    async def hydrate(self, token: str, *, force: bool = False, with_secrets: bool = True) -> bool:
        """Refresh the cached group pack; ``True`` when a new one landed.

        The fetch, check and write are :class:`GroupPackHydrator`'s; what
        this adds is the session's half — an admin moving somebody between
        groups should change what they have, not tell them to restart.
        """
        if with_secrets:
            await self._refresh_shell_secrets(token)
        landed = await self._hydrator.hydrate(token, force=force)
        # Landed or not: a pack that did not verify before (nobody signed in yet) may now.
        OrganisationPolicy.refresh(self._settings)
        if landed:
            self._follow_telemetry()
        if not landed and not self._reload_owed:
            return False
        # A pack that failed to load is not current: an unchanged answer (304) for it
        # must not leave the session on the broken one until igni restarts.
        if self._session.reload_group_agents():
            self._reload_owed = False
            logger.info("group-policy: group agents reloaded")
            return True
        self._reload_owed = True
        return landed
