"""The VM's own credential, and the access token igni keeps from it.

igni server's ``docs/service-identity.md`` §16, ``docs/CLOUD.md`` §9. A
producer's VM runs with nobody present, so it holds a **VM credential**
of its own — the platform never mints a producer a token. Every token
igni needs is an exchange of it, and every exchange rotates it:

* **A person's** first credential comes when they sign in through the
  gateway: the gateway hands igni the person's session
  (``vm_sign_in``), igni exchanges it (``vm-sign-in`` grant) and keeps
  the credential it gets; a sign-in igni server did not answer is tried
  again a few times (``SIGN_IN_RETRY_SECONDS``), a refusal never.
  **An app's** the node agent writes to the producer's volume once,
  when the app's VM is first made.
* The credential lives in ``IGNI_VM_CREDENTIAL_FILE`` (on the volume,
  ``0600``, replaced atomically and fsynced). The access token (15
  minutes) is written to ``IGNI_ACCESS_TOKEN_FILE`` (the tmpfs), which
  every part of igni already reads on every load — so nothing else
  changes when a token is renewed.
* **Renewing** (``vm-credential`` grant): a minute before the token
  expires, after a restore, and on demand. One exchange at a time
  (single flight). The answer's new credential is written — durably —
  **before** the token is: a crash after the exchange and before the
  write leaves the rotated-away credential on the volume, and
  presenting it again is reuse, which revokes the whole family on igni
  server; a person then signs in again, an app is re-issued. The window
  is one round trip and an fsync; the write is the first thing done
  with the answer. The writes run off the event loop (the volume is
  network storage).
* **After a pause.** A VM paused past its renewal wakes with the timer
  overdue — seen by the wall clock, as the guest is not told it was
  paused. Renewing then shared the VM's one vCPU with the request that
  woke it (its WebSocket handshake, then igni's first answer), so the
  renewal waits for that first answer — and, while the token still has
  life, for the burst of requests a window sends with it, as after a
  restore. An expired one is renewed as soon as the first answer is
  out: the next call to igni server needs it. Meanwhile an expired token
  is never handed out (:mod:`igni_cloud.credentials`): a call to igni
  server waits in :meth:`VmCredentials.ready` for the renewal, or
  renews at once — the rotation rules above unchanged.
* **Who hears of it.** Each change of state is told (``on_state``), and
  each token written (``on_token``): a running igni that holds the token
  it read before re-reads it, and one that started without any reads
  igni server's models and its group's pack then (``docs/CLOUD.md`` §9).
* **What it was used for.** Each exchange says ``use``: ``client`` when
  a client was connected since the last one, ``scheduled_run`` after a
  scheduled run succeeded (renewed at once, so igni server hears it the
  same day), ``none`` for a bare renewal. igni server moves a person's
  90-day idle clock only for the first two
  (``docs/service-identity.md`` §16).
* ``invalid_grant`` — revoked, reused, expired after 90 idle days, the
  person signed out or was removed, the app deleted: a person's VM
  **needs sign-in**, an app's **needs re-issue**. Said to the windows
  and in ``activity.json`` (``credential``); the token is removed, so
  nothing goes on using one the server no longer stands behind.

Until there is a credential igni is bound and works locally — its
database, its sessions — and whatever needs igni server or a service
says "needs sign-in" (``NotSignedIn``) until one arrives, which it does
without a restart.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from collections.abc import Awaitable, Callable
from enum import StrEnum
from pathlib import Path
from typing import ClassVar

import httpx
from pydantic import BaseModel, ValidationError

from igni_cloud.guest.credential_use import CredentialUse
from igni_cloud.guest.files import AtomicFile
from igni_cloud.guest.watch import DirectoryWatch
from igni_cloud.producer import ProducerRef, UnknownProducer
from igni_core.core.activity import ActivityRegistry, BusyKind, Lease, background
from igni_core.core.activity.http import BusyAsyncClient
from igni_core.core.auth.schemas import UserInfo

logger = logging.getLogger(__name__)


class CredentialState(StrEnum):
    #: A credential, and a token from it.
    READY = "ready"
    #: A person's VM before their first sign-in through the gateway, or
    #: after their credential was revoked: they must sign in.
    NEEDS_SIGN_IN = "needs_sign_in"
    #: An app's VM whose credential is gone: an org admin re-issues it.
    NEEDS_REISSUE = "needs_reissue"
    #: igni server could not be reached; the last token holds until it expires.
    UNREACHABLE = "unreachable"


class TokenGrant(BaseModel):
    """igni server's answer to a ``vm-sign-in`` or ``vm-credential`` exchange."""

    access_token: str
    token_type: str = "Bearer"  # noqa: S105 — the OAuth token type, not a token
    expires_in: int = 900
    vm_credential: str


class InvalidGrant(Exception):
    """igni server refused the grant: the credential is no good any more."""


class ExchangeFailed(Exception):
    """igni server did not answer the exchange (network, 5xx): try again later."""

    def __init__(self, message: str, *, transient: bool = True) -> None:
        super().__init__(message)
        #: Whether asking again may get another answer (``False``: a 4xx refusal).
        self.transient = transient


class VmCredentialExchange:
    """``POST {igni}/v1/oauth/token`` with the VM grants."""

    PATH: ClassVar[str] = "/v1/oauth/token"
    SIGN_IN_GRANT: ClassVar[str] = "urn:igni:params:oauth:grant-type:vm-sign-in"
    CREDENTIAL_GRANT: ClassVar[str] = "urn:igni:params:oauth:grant-type:vm-credential"
    TIMEOUT_SECONDS: ClassVar[float] = 15.0

    def __init__(
        self,
        api_url: Callable[[], str | None],
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._api_url = api_url
        self._transport = transport
        self._client: httpx.AsyncClient | None = None

    #: Whose session a token is: the person's address, for the windows to name them.
    ME_PATH: ClassVar[str] = "/v1/portal/me"
    #: The address is only for showing: a slow answer holds a sign-in up this long at most.
    ME_TIMEOUT_SECONDS: ClassVar[float] = 5.0

    def client(self) -> httpx.AsyncClient:
        """One client for the VM's life, made at its first exchange.

        Making one builds a TLS context (the CA bundle read and parsed) on
        the event loop; a renewal that comes due while the VM is paused
        runs right after the unpause, beside the request that woke it.
        No connection is kept between exchanges (minutes apart, across
        pauses and restores): each opens its own, as before.
        """
        if self._client is None:
            self._client = BusyAsyncClient(
                timeout=self.TIMEOUT_SECONDS,
                transport=self._transport,
                limits=httpx.Limits(max_keepalive_connections=0),
                busy_holder="igni-server",
            )
        return self._client

    async def aclose(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            await client.aclose()

    async def sign_in(
        self,
        session_token: str,
        organisation: str | None = None,
        occasion: str | None = None,
        *,
        space: str | None = None,
    ) -> TokenGrant:
        """``space``: the person's further space this VM is, which their session is bought for (§17.7)."""
        form = {"grant_type": self.SIGN_IN_GRANT, "subject_token": session_token}
        if space:
            form["space"] = space
        if organisation:
            form["organisation"] = organisation
        if occasion:
            form["occasion"] = occasion
        return await self._exchange(form)

    async def rotate(self, vm_credential: str, use: CredentialUse | None = None) -> TokenGrant:
        form = {"grant_type": self.CREDENTIAL_GRANT, "vm_credential": vm_credential}
        if use is not None:
            form["use"] = use.value
        return await self._exchange(form)

    async def email_of(self, access_token: str) -> str:
        """The address of the person ``access_token`` is a session of; empty when igni server does not say.

        Never raises: a VM igni server could not name signs in all the same,
        and its windows show nobody until a later token is answered.
        """
        api_url = self._api_url()
        if not api_url:
            return ""
        try:
            response = await self.client().get(
                f"{api_url.rstrip('/')}{self.ME_PATH}",
                headers={"Authorization": f"Bearer {access_token}"},
                timeout=self.ME_TIMEOUT_SECONDS,
            )
        except httpx.HTTPError as exc:
            logger.info("igni server could not say whose VM this is: %s", exc)
            return ""
        if response.status_code != 200:
            logger.info("igni server answered %s when asked whose VM this is", response.status_code)
            return ""
        try:
            return UserInfo.model_validate_json(response.content).email
        except ValidationError:
            logger.info("igni server's answer naming this VM's person is malformed")
            return ""

    async def _exchange(self, form: dict[str, str]) -> TokenGrant:
        api_url = self._api_url()
        if not api_url:
            raise ExchangeFailed("no igni server is configured")
        try:
            response = await self.client().post(f"{api_url.rstrip('/')}{self.PATH}", data=form)
        except httpx.HTTPError as exc:
            raise ExchangeFailed(f"igni server could not be reached: {exc}") from exc
        if response.status_code == 400 and self._error_of(response) == "invalid_grant":
            raise InvalidGrant(self._description_of(response))
        if response.status_code != 200:
            raise ExchangeFailed(
                f"igni server answered {response.status_code}",
                transient=self._transient(response.status_code),
            )
        try:
            return TokenGrant.model_validate_json(response.content)
        except ValidationError as exc:
            raise ExchangeFailed(f"igni server's answer is malformed: {exc}") from exc

    @staticmethod
    def _transient(status: int) -> bool:
        return status >= 500 or status in (408, 429)

    @staticmethod
    def _error_of(response: httpx.Response) -> str:
        try:
            return str(response.json().get("error", ""))
        except ValueError:
            return ""

    @staticmethod
    def _description_of(response: httpx.Response) -> str:
        try:
            return str(response.json().get("error_description", "") or "invalid_grant")
        except ValueError:
            return "invalid_grant"


class CredentialFile:
    """``IGNI_VM_CREDENTIAL_FILE``: the credential, on the producer's volume."""

    MODE: ClassVar[int] = 0o600

    def __init__(self, path: Path) -> None:
        self.path = path

    def read(self) -> str | None:
        try:
            value = self.path.read_text(encoding="utf-8").strip()
        except OSError:
            return None
        return value or None

    def write(self, credential: str) -> None:
        """Replace it so that a crash leaves the old one or the new, and the new survives."""
        AtomicFile(self.path, mode=self.MODE).write(credential.encode())
        # The rename itself must reach the disk before the token is used.
        directory = os.open(self.path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


class StateChange(BaseModel):
    state: CredentialState
    message: str = ""
    #: Whether scheduled tasks are pending in this VM (a sign-in is wanted for them).
    scheduled: bool = False
    #: How many due scheduled runs wait for the sign-in.
    waiting: int = 0


class VmCredentials:
    """Keeps an access token from the VM credential, renewing it before it lapses."""

    #: Renewed this long before the token expires.
    RENEW_BEFORE_SECONDS: ClassVar[float] = 60.0
    #: After igni server could not be reached.
    RETRY_SECONDS: ClassVar[float] = 30.0
    #: A timer this much later than its due time by the wall clock slept through a pause.
    OVERSLEPT_SECONDS: ClassVar[float] = 5.0
    #: A token with less than this left is not handed out (a request takes a moment).
    SEND_MARGIN_SECONDS: ClassVar[float] = 5.0
    #: Between tries of a sign-in igni server did not answer; after the last, the person signs in again.
    SIGN_IN_RETRY_SECONDS: ClassVar[tuple[float, ...]] = (5.0, 15.0, 30.0, 60.0, 120.0)

    def __init__(
        self,
        *,
        credential_file: CredentialFile,
        token_file: Path,
        exchange: VmCredentialExchange,
        producer: str,
        owner: str | None = None,
        on_state: Callable[[StateChange], None] | None = None,
        on_token: Callable[[], None] | None = None,
        after_wake: Callable[..., Awaitable[None]] | None = None,
        in_use: Callable[[], bool] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._credential = credential_file
        self._token = AtomicFile(token_file)
        self._exchange = exchange
        #: ``person:<id>``, ``app:<id>`` or ``space:<id>``.
        self._producer = producer
        #: A space's owner: its app, or the person whose further space it is.
        self._owner = owner
        self._on_state = on_state
        #: Told after every token written: the first, and each renewal.
        self._on_token = on_token
        #: Until the first answer after a wake (``burst=True``: and the requests sent with it).
        self._after_wake = after_wake
        #: Whether a client is connected now.
        self._in_use = in_use
        #: The use seen since the last exchange, said at the next one.
        self._used: CredentialUse | None = None
        self._clock = clock
        self._lock = asyncio.Lock()
        self._expires_at = 0.0
        self._state = CredentialState.NEEDS_SIGN_IN
        self._message = ""
        self._timer: asyncio.Future[None] | None = None
        self._watcher: asyncio.Future[None] | None = None
        self._sign_in_retry: asyncio.Future[None] | None = None
        #: The session, organisation and occasion the pending retry signs in with.
        self._retrying: tuple[str, str | None, str | None] | None = None
        #: The person's address, as igni server last said it; empty until then, and on an app's VM.
        self._email = ""
        #: Whether to ask for it with the next token: after each sign-in, and until igni server says.
        self._email_due = True

    @property
    def state(self) -> CredentialState:
        return self._state

    @property
    def is_app(self) -> bool:
        """Nobody signs it in — an app, or an app's space: its credential is re-issued."""
        try:
            return ProducerRef.parse(self._producer, owner=self._owner).unattended
        except UnknownProducer:
            return False

    @property
    def space(self) -> str | None:
        """The person's further space this VM is, named when it signs in; ``None`` for any other VM."""
        try:
            producer = ProducerRef.parse(self._producer, owner=self._owner)
        except UnknownProducer:
            return None
        return producer.id if producer.persons_space else None

    @property
    def expires_at(self) -> float:
        return self._expires_at

    @property
    def email(self) -> str:
        """The address of the person this VM signs in as; empty until igni server has said it.

        Fleet sets no ``IGNI_EMAIL``, and the session's token names nobody's
        address, so igni asks igni server with the first token after each
        sign-in (and with each later one until it answers) before it says
        the credential is ready: a window then names the person from the
        start, and is not shown as signed out. An app's VM, or an app's
        space, names nobody and never asks.
        """
        return self._email

    async def start(self) -> None:
        """Renew from the credential on the volume, if there is one; else wait for a sign-in."""
        ActivityRegistry.shared().on_rearm(self._schedule_soon)
        if self._credential.read() is None:
            self._set(self._lacking(), "no VM credential yet")
            # An app's is written to the volume by the node agent; take it
            # when it appears, without a restart.
            self._watcher = background.daemon(self._wait_for_file(), name="vm-credential-file")
            return
        await self.refresh()

    #: Between looks for the credential file where its directory cannot be watched.
    FILE_POLL_SECONDS: ClassVar[float] = 5.0

    async def _wait_for_file(self) -> None:
        directory = DirectoryWatch(self._credential.path.parent)
        try:
            while self._credential.read() is None:
                if directory.watching or directory.start():
                    await directory.wait(None)
                else:
                    await asyncio.sleep(self.FILE_POLL_SECONDS)
        finally:
            directory.close()
        # Not forced: a sign-in writes this file too, and one seen before the
        # sign-in had finished (at once, where inotify watches) must not renew
        # the credential just issued. A file the node agent wrote is not fresh.
        if self._state is not CredentialState.READY:
            await self.refresh(force=False)

    def expired(self) -> bool:
        """The token in the file may no longer be sent (wall clock)."""
        return bool(self._expires_at) and (
            self._expires_at - self._clock() <= self.SEND_MARGIN_SECONDS
        )

    async def ready(self) -> None:
        """Until the token may be sent: wait for a renewal under way, or renew it now.

        Single flight with every other renewal (the lock); one renewed
        meanwhile is fresh and not renewed again. A server that could
        not be reached is tried again by its timer, not by every caller.
        """
        if self.expired() and self._state is CredentialState.READY:
            await self.refresh(force=False)

    async def stop(self) -> None:
        ActivityRegistry.shared().off_rearm(self._schedule_soon)
        for task in (self._timer, self._watcher, self._sign_in_retry):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        self._timer = self._watcher = self._sign_in_retry = None
        await self._exchange.aclose()

    def note_use(self, use: CredentialUse) -> None:
        """Say ``use`` at the next exchange; a scheduled run outranks a client."""
        if self._used is not CredentialUse.SCHEDULED_RUN:
            self._used = use

    def use_now(self) -> CredentialUse:
        """What the next exchange says it was used for."""
        if self._used is not None:
            return self._used
        if self._in_use is not None and self._in_use():
            return CredentialUse.CLIENT
        return CredentialUse.NONE

    async def sign_in(
        self, session_token: str, organisation: str | None = None, occasion: str | None = None
    ) -> StateChange:
        """The gateway handed the person's session: exchange it for the VM's own credential.

        The same session sent again while its retry waits keeps that retry's schedule.
        """
        retry = self._sign_in_retry
        if retry is not None and not retry.done():
            if self._retrying == (session_token, organisation, occasion):
                return self._change()
            retry.cancel()
        self._sign_in_retry = self._retrying = None
        return await self._sign_in(session_token, organisation, occasion, tries=0)

    async def _sign_in(
        self, session_token: str, organisation: str | None, occasion: str | None, *, tries: int
    ) -> StateChange:
        """One try of a sign-in; one igni server did not answer is tried again later, a few times."""
        async with self._lock, self._busy():
            if tries and self._state is CredentialState.READY:
                return self._change()
            try:
                grant = await self._exchange.sign_in(
                    session_token, organisation, occasion, space=self.space
                )
            except InvalidGrant as exc:
                self._set(CredentialState.NEEDS_SIGN_IN, f"the sign-in was refused: {exc}")
                return self._change()
            except ExchangeFailed as exc:
                if not exc.transient:
                    self._set(CredentialState.NEEDS_SIGN_IN, f"the sign-in was refused: {exc}")
                elif tries >= len(self.SIGN_IN_RETRY_SECONDS):
                    self._set(CredentialState.NEEDS_SIGN_IN, f"{exc}; sign in again")
                else:
                    delay = self.SIGN_IN_RETRY_SECONDS[tries]
                    self._set(CredentialState.UNREACHABLE, f"{exc}; trying again in {delay:g} s")
                    self._retrying = (session_token, organisation, occasion)
                    self._sign_in_retry = background.daemon(
                        self._sign_in_after(
                            delay, session_token, organisation, occasion, tries + 1
                        ),
                        name="vm-sign-in-retry",
                    )
                return self._change()
            # A sign-in: whose address it is is asked again, in case it changed.
            self._email_due = True
            await self._take(grant)
            # The file the watcher waits for is the one just written: it has
            # nothing left to do, and seeing the file would only renew it again.
            watcher, self._watcher = self._watcher, None
            if watcher is not None:
                watcher.cancel()
        return self._change()

    async def _sign_in_after(
        self,
        delay: float,
        session_token: str,
        organisation: str | None,
        occasion: str | None,
        tries: int,
    ) -> None:
        """Try the sign-in again in ``delay`` seconds."""
        await asyncio.sleep(delay)
        await self._sign_in(session_token, organisation, occasion, tries=tries)

    async def refresh(self, *, force: bool = True) -> StateChange:
        """Exchange the credential for a token. Single flight: a second caller waits for the first."""
        async with self._lock, self._busy():
            if not force and self._fresh():
                return self._change()
            credential = self._credential.read()
            if credential is None:
                self._set(self._lacking(), "no VM credential")
                return self._change()
            use = self.use_now()
            try:
                grant = await self._exchange.rotate(credential, use)
            except InvalidGrant as exc:
                self._revoked(str(exc))
                return self._change()
            except ExchangeFailed as exc:
                self._set(CredentialState.UNREACHABLE, str(exc))
                self._arm(self.RETRY_SECONDS)
                return self._change()
            if self._used is use:
                self._used = None
            await self._take(grant)
        return self._change()

    #: The busy holder Fleet's node agent will not suspend or pause under.
    BUSY_HOLDER: ClassVar[str] = "vm-credential"

    @classmethod
    def _busy(cls) -> Lease:
        """Busy from the exchange until the new credential is on the disk: a pause would lose it."""
        return ActivityRegistry.shared().hold(
            BusyKind.BACKGROUND, cls.BUSY_HOLDER, "exchanging the VM credential"
        )

    async def _take(self, grant: TokenGrant) -> None:
        # Off the event loop: the credential's fsyncs reach the volume.
        await asyncio.to_thread(self._write, grant)
        # Its life counts from now, not from after igni server says whose it is.
        self._expires_at = self._clock() + grant.expires_in
        if self._email_due and not self.is_app:
            # Before the token is said ready, so the windows name the person from the start.
            email = await self._exchange.email_of(grant.access_token)
            if email:
                self._email, self._email_due = email, False
        self._set(CredentialState.READY, "")
        self._arm(max(1.0, grant.expires_in - self.RENEW_BEFORE_SECONDS))
        if self._on_token is not None:
            try:
                self._on_token()
            except Exception:
                logger.exception("telling of the renewed token failed")

    def _write(self, grant: TokenGrant) -> None:
        # The new credential first: the one presented no longer works.
        self._credential.write(grant.vm_credential)
        self._token.write(grant.access_token.encode())

    def _revoked(self, reason: str) -> None:
        with contextlib.suppress(OSError):
            self._token.remove()
        self._expires_at = 0.0
        if self.is_app:
            logger.error("the app's VM credential was refused (%s): it needs re-issuing", reason)
            self._set(CredentialState.NEEDS_REISSUE, reason)
        else:
            self._set(CredentialState.NEEDS_SIGN_IN, reason)

    def _lacking(self) -> CredentialState:
        return CredentialState.NEEDS_REISSUE if self.is_app else CredentialState.NEEDS_SIGN_IN

    def _fresh(self) -> bool:
        return (
            self._state is CredentialState.READY
            and self._expires_at - self._clock() > self.RENEW_BEFORE_SECONDS
        )

    def _set(self, state: CredentialState, message: str) -> None:
        changed = state is not self._state or message != self._message
        self._state, self._message = state, message
        if changed and self._on_state is not None:
            try:
                self._on_state(self._change())
            except Exception:
                logger.exception("telling of the credential's state failed")

    def _change(self) -> StateChange:
        return StateChange(state=self._state, message=self._message)

    def _arm(self, seconds: float) -> None:
        """Renew in ``seconds`` — re-armed from the wall clock after a restore."""
        timer, self._timer = self._timer, None
        if timer is not None:
            timer.cancel()
        with contextlib.suppress(RuntimeError):
            self._timer = background.daemon(
                self._renew_in(seconds, due=self._clock() + seconds), name="vm-credential"
            )

    def _schedule_soon(self) -> None:
        """``ActivityRegistry.rearm``: the monotonic clock may be far behind the wall clock."""
        if self._expires_at:
            seconds = max(0.0, self._expires_at - self._clock() - self.RENEW_BEFORE_SECONDS)
            with contextlib.suppress(RuntimeError):
                asyncio.get_running_loop().call_soon_threadsafe(self._arm, seconds)

    async def _renew_in(self, seconds: float, *, due: float) -> None:
        """Renew in ``seconds``, due at ``due`` by the wall clock."""
        await asyncio.sleep(seconds)
        if self._after_wake is not None and self._clock() - due > self.OVERSLEPT_SECONDS:
            # Slept through a pause: not beside the request that woke the VM.
            # An expired token is wanted by the next call to igni server (a
            # model call, as likely as not): renewed as soon as the first
            # answer is out. One still good waits for the window's burst too.
            await self._after_wake(burst=not self.expired())
            # A call that needed the token may have renewed it meanwhile.
            await self.refresh(force=False)
            return
        await self.refresh()


__all__ = [
    "CredentialFile",
    "CredentialState",
    "ExchangeFailed",
    "InvalidGrant",
    "StateChange",
    "TokenGrant",
    "VmCredentialExchange",
    "VmCredentials",
]
