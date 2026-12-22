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
import time
from typing import TYPE_CHECKING

from igni_core.backend.group_pack_hydrator import GroupPackHydrator
from igni_core.core.activity import background
from igni_core.core.auth.portal_client import PortalClient
from igni_core.core.config.endpoint import is_configured
from igni_core.core.config.group_policy.cache import GroupPolicyCache
from igni_core.core.config.group_policy.policy_settings import PolicySettingsLoader
from igni_core.core.config.group_policy.revalidation import PolicyRevalidation
from igni_core.core.config.group_policy.trust import PackTrust
from igni_core.core.config.organisation_policy import OrganisationPolicy
from igni_core.core.layer import layers
from igni_core.core.observability import OtelRuntime
from igni_core.core.shell_secrets.holder import ShellSecrets
from igni_core.core.shell_secrets.use_report import SecretUseReporter, SecretUsesReport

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
    #: Between looks for the VM's token while a step waits for the first pack.
    FIRST_PACK_POLL_SECONDS = 0.25
    #: Between asks of a server that did not give the first pack.
    FIRST_PACK_RETRY_SECONDS = 2.0

    def __init__(self, session: SignInHolder, settings: Settings, portal: PortalClient) -> None:
        self._session = session
        self._settings = settings
        self._hydrator = GroupPackHydrator(settings, portal, on_stored=self._put_in_effect)
        #: The periodic re-check, if one is running.
        self._poll_task: asyncio.Task | None = None
        #: A pack landed that the session could not load; tried again on every look until it loads.
        self._reload_owed = False
        #: Whether a step no longer waits for the VM's first pack: it came, or the wait gave up.
        self._first_pack_settled = False
        #: One step waits for the first pack; the others then find it settled.
        self._first_pack_lock: asyncio.Lock | None = None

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
        if not layers.current().runs_on_the_persons_computer():
            SecretUseReporter.shared().use_sender(self.report_secret_uses)

    async def report_secret_uses(self, report: SecretUsesReport) -> bool:
        """Send igni server the jobs that name secrets; ``False`` without a token or off a cloud VM."""
        token = self._session.cloud_auth.access_token
        if not token or layers.current().runs_on_the_persons_computer():
            return False
        return await self._hydrator.portal.report_secret_uses(token, report)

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
        if await self.until_first_pack():
            # The pack came while the step waited: it is seconds old.
            return PolicyRevalidation(changed=True)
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
        """Refresh the cached group pack, then the VM's secrets; ``True`` when a new pack landed.

        The fetch, check and write are :class:`GroupPackHydrator`'s; what
        this adds is the session's half — an admin moving somebody between
        groups should change what they have, not tell them to restart.
        The pack goes first, so a slow secrets answer never holds the policy back.
        """
        changed = await self._hydrate_pack(token, force=force)
        if with_secrets:
            await self._refresh_shell_secrets(token)
        return changed

    async def _hydrate_pack(self, token: str, *, force: bool) -> bool:
        """Refresh the cached group pack and put it in effect; ``True`` when a new one landed."""
        landed = await self._hydrator.hydrate(token, force=force)
        # Landed or not: a pack that did not verify before (nobody signed in yet) may now.
        self._put_in_effect()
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

    def _put_in_effect(self) -> None:
        """Publish the policy the stored pack holds for whoever is signed in now; never raises."""
        OrganisationPolicy.refresh(self._settings)

    async def until_first_pack(self) -> bool:
        """In a cloud VM that never had its group's policy, hold the step until it is in, bounded; never raises.

        A fresh VM loads its settings before its token exists, so its first
        steps would decide their calls in Ask while the pack is on its way.
        On a person's computer, or once the pack came or the wait gave up,
        this returns at once. ``True`` when this call waited and the pack came.
        """
        if self._first_pack_settled or layers.current().runs_on_the_persons_computer():
            return False
        if self._first_pack_lock is None:
            self._first_pack_lock = asyncio.Lock()
        async with self._first_pack_lock:
            if self._first_pack_settled:
                return False
            came = False
            try:
                came = await self._wait_for_first_pack()
            except Exception:  # noqa: BLE001 — a step outranks the wait
                logger.exception("group-policy: the wait for the group's first policy failed")
            # Not on a cancel: the next step waits in its place.
            self._first_pack_settled = True
            return came

    async def _wait_for_first_pack(self) -> bool:
        """Wait for the token and the first verified pack, asking the server, until the bound; ``True`` when it came."""
        if self._pack_in(self._trust()):
            # The token may have come after the settings loaded: the stored pack holds now.
            self._put_in_effect()
            return False
        limit = float(self._settings.group_policy.first_pack_wait_seconds)
        if limit <= 0 or not is_configured(self._settings.api_url):
            # No igni server set: no pack can come, so there is nothing to wait for.
            return False
        started = time.monotonic()
        deadline = started + limit
        asked = False
        while (remaining := deadline - time.monotonic()) > 0:
            token = self._session.cloud_auth.access_token or self._trust().session.token
            landed = False
            if not token:
                await asyncio.sleep(min(self.FIRST_PACK_POLL_SECONDS, remaining))
            else:
                try:
                    # The first ask is not forced: a fetch that stored the pack while this one
                    # queued behind it leaves nothing to ask.
                    landed = await asyncio.wait_for(
                        self._hydrate_pack(token, force=asked), timeout=remaining
                    )
                except asyncio.TimeoutError:
                    pass
                except Exception as exc:  # noqa: BLE001 — asked again until the bound
                    logger.warning("group-policy: the first pack could not be fetched: %s", exc)
                asked = True
            if self._pack_in(self._trust()):
                self._put_in_effect()
                if not landed:
                    # Built while the pack did not verify; a pack that landed has rebuilt them.
                    self._session.reload_group_agents()
                logger.info(
                    "group-policy: the step waited %.1fs for the group's first policy",
                    time.monotonic() - started,
                )
                return True
            if token:
                await asyncio.sleep(
                    min(self.FIRST_PACK_RETRY_SECONDS, max(0.0, deadline - time.monotonic()))
                )
        logger.error(
            "group-policy: no group policy from igni server after %.0fs; this VM's calls are "
            "decided in Ask until it comes",
            limit,
        )
        return False

    def _trust(self) -> PackTrust:
        """What a stored pack is checked against now, with the token as it is on disk now."""
        return PackTrust.from_settings(self._settings)

    def _pack_in(self, trust: PackTrust) -> bool:
        """Whether nothing is owed: no igni server to ask, or a stored pack (or its signed absence) verifies."""
        if not trust.expects_pack:
            return True
        try:
            cache = GroupPolicyCache.for_data_dir(self._settings.storage.data_dir)
            return cache.verified_pack(trust).status in ("applied", "absent")
        except (OSError, ValueError) as exc:
            logger.warning("group-policy: the stored pack could not be read: %s", exc)
            return False
