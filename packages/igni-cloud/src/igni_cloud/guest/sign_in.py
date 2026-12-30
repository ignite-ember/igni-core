"""The VM's own credential, as the guest contract keeps it while igni serves.

``docs/CLOUD.md`` §9. Only a VM bound through ``producer.env`` keeps one
(:class:`~igni_cloud.guest.credential.VmCredentials`); its token is the
one igni server's clients read (:class:`~igni_cloud.credentials.EnvironmentCredentials`),
each change of its state is pushed to the windows and rewritten into
``activity.json``, and it is renewed after a restore.

A change is pushed once, to the clients connected then. A client that
connects later is sent the state last pushed, to it alone, as it
attaches: one that connected after the credential was refused would
otherwise never learn it, and see its runs fail with the model
provider's bare 401 instead.

A person's due scheduled runs are held while the VM needs a sign-in
(:class:`~igni_cloud.guest.scheduled_runs.ScheduledRunHold`). Each push
says whether scheduled tasks are pending (``scheduled``) and how many
runs wait (``waiting``), and is sent again when either changes while a
sign-in is needed — a task stored then is the gateway's cue to sign the
VM in with the connected person's own session. A successful run is
said at once as the VM's ``use``.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

from igni_cloud.credentials import EnvironmentCredentials
from igni_cloud.guest.binding import ProducerEnv
from igni_cloud.guest.credential import (
    CredentialFile,
    CredentialState,
    StateChange,
    VmCredentialExchange,
    VmCredentials,
)
from igni_cloud.guest.credential_use import CredentialUse
from igni_cloud.guest.paths import GuestPaths
from igni_cloud.guest.ports import GuestTransport
from igni_cloud.guest.resume import Restored, RestoreStep, RestoreWatch
from igni_cloud.guest.scheduled_runs import ScheduledRunHold
from igni_core.core.activity import background
from igni_core.protocol import messages as msg
from igni_core.protocol.schemas.enums import PushChannel

logger = logging.getLogger(__name__)


class GuestCredential:
    """The VM credential's keeper while igni serves, and who hears of it."""

    def __init__(
        self, tokens: EnvironmentCredentials, *, after_wake: Callable[..., Awaitable[None]]
    ) -> None:
        #: The credentials igni server's clients read: told who keeps the token while serving.
        self.tokens = tokens
        self._after_wake = after_wake
        #: The keeper, once a VM bound through ``producer.env`` serves.
        self.keeper: VmCredentials | None = None
        self._transport: GuestTransport | None = None
        self._moved: Callable[[], None] = lambda: None
        self._signed_in: Callable[[], None] = lambda: None
        self._renewed: Callable[[], None] = lambda: None
        #: The state last pushed to the windows; ``None`` before the keeper said any.
        self._last: StateChange | None = None
        #: A person's scheduled runs, held while the VM needs a sign-in.
        self.runs = ScheduledRunHold()
        #: Whether this VM's runs follow its credential (a person's).
        self._holds = False

    def open(
        self,
        bound: ProducerEnv | None,
        api_url: Callable[[], str | None] | None,
        *,
        transport: GuestTransport,
        moved: Callable[[], None],
        signed_in: Callable[[], None] | None = None,
        renewed: Callable[[], None] | None = None,
    ) -> None:
        """Make the keeper, for a VM bound to a producer through ``producer.env``.

        ``moved`` is called after each change of its state has been pushed;
        ``signed_in`` each time the state becomes ``ready`` from anything
        else (the first good credential, a sign-in after a refusal);
        ``renewed`` after every token written, the first and each renewal.
        """
        self._transport = transport
        self._moved = moved
        if signed_in is not None:
            self._signed_in = signed_in
        if renewed is not None:
            self._renewed = renewed
        if bound is None or api_url is None:
            # Nothing keeps a credential here: nothing for runs to wait for.
            self.runs.release()
            return
        # Read now: ``producer.env`` named the files after igni started.
        paths = GuestPaths.from_env()
        self.keeper = VmCredentials(
            credential_file=CredentialFile(paths.vm_credential),
            token_file=paths.token,
            exchange=VmCredentialExchange(api_url),
            producer=bound.producer,
            owner=bound.owner,
            on_state=self._state_moved,
            on_token=self._renewed,
            after_wake=self._after_wake,
            in_use=lambda: transport.client_count > 0,
        )
        self._holds = ScheduledRunHold.for_person(bound.producer, owner=bound.owner)
        if self._holds:
            self.runs.follow(self.keeper.state)
            self.runs.listen(reported=self._runs_moved, ran=self._ran)

    def serve(self, restores: RestoreWatch) -> None:
        """Start keeping the token, renewed after every restore."""
        keeper = self.keeper
        if keeper is None:
            return
        # Its token is the one igni server's clients read: never handed out expired.
        self.tokens.kept_by(keeper)
        if self._transport is not None:
            # A client that connects after a change still hears of it.
            self._transport.watch_connections(self._client_moved)
        restores.on_restore(self._renew, when=RestoreStep.LATER)
        background.start(keeper.start(), holder="vm-credential", reason="a token from it")

    def state(self) -> str | None:
        """What ``activity.json`` says of the credential."""
        return self.keeper.state.value if self.keeper is not None else None

    def waiting(self) -> int:
        """What ``activity.json`` says of the due runs waiting for a sign-in."""
        return self.runs.waiting if self._holds else 0

    async def sign_in(
        self, session_token: str, organisation: str | None = None, occasion: str | None = None
    ) -> StateChange:
        """The gateway handed the person's session (``vm_sign_in``): get the VM its credential."""
        if self.keeper is None:
            return StateChange(state=CredentialState.NEEDS_SIGN_IN, message="not a producer's VM")
        return self._said(await self.keeper.sign_in(session_token, organisation, occasion))

    async def stop(self) -> None:
        self.runs.close()
        if self._holds:
            self.runs.release()
        if self.keeper is not None:
            self.tokens.kept_by(None)
            await self.keeper.stop()

    def _said(self, change: StateChange) -> StateChange:
        """The keeper's state with what the scheduler says: tasks pending, runs waiting."""
        if not self._holds:
            return change
        return change.model_copy(update={"scheduled": self.runs.pending, "waiting": self.waiting()})

    def _state_moved(self, change: StateChange) -> None:
        """Tell the windows, and the node agent through ``activity.json``."""
        if self._holds:
            self.runs.follow(change.state)
        change = self._said(change)
        if change.state is not CredentialState.READY:
            logger.warning("VM credential: %s (%s)", change.state.value, change.message)
        was_ready = self._last is not None and self._last.state is CredentialState.READY
        self._last = change
        self._push(change)
        self._moved()
        if change.state is CredentialState.READY and not was_ready:
            try:
                self._signed_in()
            except Exception:  # noqa: BLE001 — a listener must not undo the credential
                logger.exception("telling igni the VM is signed in failed")

    def _runs_moved(self) -> None:
        """What is pending or waiting changed: said again while a sign-in is needed."""
        keeper = self.keeper
        if (
            keeper is not None
            and keeper.state is not CredentialState.READY
            and self._last is not None
        ):
            self._last = self._said(self._last)
            self._push(self._last)
        self._moved()

    def _ran(self, succeeded: bool) -> None:
        """A successful scheduled run is use: igni server hears it at once."""
        keeper = self.keeper
        if not succeeded or keeper is None or keeper.state is not CredentialState.READY:
            return
        keeper.note_use(CredentialUse.SCHEDULED_RUN)
        background.start(
            keeper.refresh(), holder="vm-credential-use", reason="a scheduled run's use"
        )

    def _client_moved(self, event: str, client_id: str) -> None:
        """A client attached: it is use, and it is sent the state last pushed, to it alone."""
        if event != "attached":
            return
        if self.keeper is not None:
            self.keeper.note_use(CredentialUse.CLIENT)
        if self._last is None:
            return
        self._push(self._last, to_client=client_id)

    def _push(self, change: StateChange, *, to_client: str = "") -> None:
        if self._transport is None:
            return
        push = msg.PushNotification(channel=PushChannel.VM_CREDENTIAL, payload=change.model_dump())
        background.daemon(
            self._transport.send(push.address_to(to_client)), name="push-vm-credential"
        )

    async def _renew(self, _restored: Restored) -> None:
        if self.keeper is not None:
            await self.keeper.refresh(force=False)


__all__ = ["GuestCredential"]
