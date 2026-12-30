"""A person's cloud VM names them to its windows, and they are not shown as signed out.

``docs/CLOUD.md`` §9. A window reads who is signed in from the status's
``cloud_email``, and shows the sign-in wall without it. On a desktop the
address is in ``credentials.json``; in a VM it came only from
``IGNI_EMAIL``, which Fleet never sets, and the session token igni server
issues names nobody's address. So a window on a person's VM, a phone's
included, was shown as signed out while the VM was signed in (found on
the simulators, 2026-12-29).

The VM's credential keeper now asks igni server (``GET /v1/portal/me``)
with the first token after each sign-in, before it says the credential is
ready, and with each later token until igni server answers. An app's VM,
or an app's space, names nobody and never asks.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock
from urllib.parse import parse_qs

import httpx
import pytest
import yaml
from igni_cloud.credentials import EnvironmentCredentials
from igni_cloud.guest.binding import ProducerEnv
from igni_cloud.guest.credential import (
    CredentialFile,
    CredentialState,
    StateChange,
    VmCredentialExchange,
    VmCredentials,
)
from igni_cloud.guest.resume import RestoreWatch
from igni_cloud.guest.sign_in import GuestCredential

from igni_core.backend.group_pack_hydrator import GroupPackHydrator
from igni_core.backend.group_policy_sync import GroupPolicySync
from igni_core.backend.login_coordinator import LoginCoordinator
from igni_core.backend.server_auth import AuthController
from igni_core.backend.server_context import ContextController
from igni_core.backend.session_router import SessionRouter
from igni_core.core.auth.credentials import CredentialSource
from igni_core.core.auth.discovery import ServerDiscovery
from igni_core.core.auth.portal_client import PortalClient
from igni_core.core.config.group_policy.layout import GroupPolicyLayout
from igni_core.core.config.group_policy.meta import PackMetaStore
from igni_core.core.config.models import ModelRegistry
from igni_core.core.config.settings_loader import SettingsLoader
from igni_core.core.config.user_config_store import UserConfigStore
from igni_core.core.layer import Layer, layers
from igni_core.core.paths import CONFIG_DIR
from igni_core.core.session.core import Session
from igni_core.core.session.pending_messages import PendingMessageStore
from tests.session_factory import stub_project

SERVER = "https://igni.acme.example"
SESSION = "ada-s-session"
ADA = "ada@acme.example"
#: When the tokens of a test run out: well after it ends.
_EXPIRES = int(time.time()) + 3600
_REAL_CLIENT = httpx.Client


def _jwt(generation: int) -> str:
    """A session igni server issues Ada's VM: her id, her organisation, no address."""
    claims = {"sub": "u-ada", "org": "org-acme", "kind": "person", "exp": _EXPIRES}
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"header.{payload}.sig{generation}"


class Igni:
    """igni server: the VM grants, and ``/v1/portal/me`` for whose session a token is."""

    def __init__(self) -> None:
        self.generation = 0
        self.email = ADA
        #: How ``/v1/portal/me`` answers: ``None`` as igni server does, or a response or error.
        self.me: httpx.Response | Exception | None = None
        #: The ``Authorization`` of each ``/v1/portal/me``.
        self.asked: list[str] = []
        #: Whether a window could have been told the credential is ready when igni was asked.
        self.ready_when_asked: list[bool] = []
        self.keeper: VmCredentials | None = None

    async def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == VmCredentialExchange.ME_PATH:
            self.asked.append(request.headers["authorization"])
            if self.keeper is not None:
                self.ready_when_asked.append(self.keeper.state is CredentialState.READY)
            if isinstance(self.me, Exception):
                raise self.me
            if self.me is not None:
                return self.me
            return httpx.Response(200, json={"user_id": "u-ada", "email": self.email})
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        if form["grant_type"].endswith("vm-sign-in"):
            assert form["subject_token"] == SESSION
        else:
            assert form["vm_credential"] == f"igvm1.org.c.{self.generation}.s"
        self.generation += 1
        return httpx.Response(
            200,
            json={
                "access_token": _jwt(self.generation),
                "expires_in": 900,
                "vm_credential": f"igvm1.org.c.{self.generation}.s",
            },
        )


class Vm:
    """The VM's credential keeper and the credentials igni reads, against :class:`Igni`."""

    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        producer: str = "person:u-ada",
        owner: str | None = None,
    ) -> None:
        self.igni = Igni()
        self.credential = CredentialFile(tmp_path / "vol" / "vm-credential")
        self.credential.path.parent.mkdir(parents=True, exist_ok=True)
        token = tmp_path / "run" / "token"
        self.changes: list[StateChange] = []
        #: The keeper's address each time it said a state: what a window is told with it.
        self.email_when_said: list[tuple[CredentialState, str]] = []
        self.keeper = VmCredentials(
            credential_file=self.credential,
            token_file=token,
            exchange=VmCredentialExchange(
                lambda: SERVER, transport=httpx.MockTransport(self.igni.handle)
            ),
            producer=producer,
            owner=owner,
            on_state=self._said,
        )
        self.igni.keeper = self.keeper
        monkeypatch.setenv(EnvironmentCredentials.TOKEN_FILE_ENV, str(token))
        monkeypatch.delenv(EnvironmentCredentials.EMAIL_ENV, raising=False)
        self.tokens = EnvironmentCredentials()
        self.tokens.kept_by(self.keeper)

    def _said(self, change: StateChange) -> None:
        self.changes.append(change)
        self.email_when_said.append((change.state, self.keeper.email))

    def email_igni_reads(self) -> str:
        """The address igni's credentials load: the one the status names."""
        loaded = self.tokens.load()
        assert loaded.ok and loaded.creds is not None
        return loaded.creds.email

    async def stop(self) -> None:
        self.tokens.kept_by(None)
        await self.keeper.stop()


@pytest.fixture
async def vm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    running = Vm(tmp_path, monkeypatch)
    yield running
    await running.stop()


async def test_a_persons_sign_in_names_them_before_the_credential_is_said_ready(vm: Vm):
    change = await vm.keeper.sign_in(SESSION, "org-acme")

    assert change.state is CredentialState.READY
    assert vm.igni.asked == [f"Bearer {_jwt(1)}"], "asked with the token just issued"
    assert vm.igni.ready_when_asked == [False], "asked before any window hears it is ready"
    assert vm.email_when_said == [(CredentialState.READY, ADA)]
    assert vm.keeper.email == ADA
    assert vm.email_igni_reads() == ADA


async def test_renewals_ask_no_more_and_a_new_sign_in_asks_again(vm: Vm):
    await vm.keeper.sign_in(SESSION)
    await vm.keeper.refresh()
    await vm.keeper.refresh()
    assert vm.igni.asked == [f"Bearer {_jwt(1)}"], "once per sign-in, not at every renewal"
    assert vm.email_igni_reads() == ADA

    vm.igni.email = "ada.lovelace@acme.example"  # she changed her address
    await vm.keeper.sign_in(SESSION)

    assert vm.igni.asked == [f"Bearer {_jwt(1)}", f"Bearer {_jwt(4)}"]
    assert vm.email_igni_reads() == "ada.lovelace@acme.example"


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(500),
        httpx.Response(401, json={"detail": "Not authenticated"}),
        httpx.Response(200, content=b"<html>a proxy's page</html>"),
        httpx.Response(200, json={"user_id": "u-ada", "email": None}),
        httpx.ConnectError("no route"),
    ],
    ids=["server-error", "refused", "not-json", "no-address", "unreachable"],
)
async def test_a_vm_igni_server_cannot_name_signs_in_all_the_same_and_asks_with_the_next_token(
    vm: Vm, answer: httpx.Response | Exception
):
    vm.igni.me = answer
    change = await vm.keeper.sign_in(SESSION)

    assert change.state is CredentialState.READY, "the address is only for showing"
    assert vm.keeper.email == "" and vm.email_igni_reads() == ""

    vm.igni.me = None  # igni server answers again
    await vm.keeper.refresh()

    assert len(vm.igni.asked) == 2, "asked again with the renewed token"
    assert vm.email_igni_reads() == ADA
    await vm.keeper.refresh()
    assert len(vm.igni.asked) == 2, "and no more once it has said"


@pytest.mark.parametrize(
    ("producer", "owner"),
    [("app:reporter", None), ("space:s-42", "app:reporter")],
    ids=["an-apps-vm", "an-apps-space"],
)
async def test_an_apps_vm_names_nobody_and_never_asks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, producer: str, owner: str | None
):
    vm = Vm(tmp_path, monkeypatch, producer=producer, owner=owner)
    vm.credential.write("igvm1.org.c.0.s")  # the node agent writes an app's
    await vm.keeper.start()
    await vm.keeper.refresh()

    assert vm.keeper.state is CredentialState.READY
    assert vm.igni.asked == []
    assert vm.email_igni_reads() == ""
    await vm.stop()


async def test_a_persons_further_space_names_its_person(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    vm = Vm(tmp_path, monkeypatch, producer="space:sp-2", owner="person:u-ada")
    await vm.keeper.sign_in(SESSION)

    assert len(vm.igni.asked) == 1
    assert vm.email_igni_reads() == ADA
    await vm.stop()


async def test_an_address_the_platform_sets_is_the_one_shown(
    vm: Vm, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv(EnvironmentCredentials.EMAIL_ENV, "ada@platform.example")
    await vm.keeper.sign_in(SESSION)

    assert vm.email_igni_reads() == "ada@platform.example"


# ── Through igni, as a window asks for the status ───────────────────────


class _TokenFileLayer(Layer):
    """The cloud layer's credentials, read from the token file, and nothing else of it."""

    def __init__(self, source: CredentialSource) -> None:
        self._source = source

    def credentials(self) -> CredentialSource | None:
        return self._source


class _Transport:
    client_count = 0

    async def send(self, _message: Any) -> None: ...

    def watch_connections(self, _watcher: Any) -> None: ...


async def _after_wake(*, burst: bool = True) -> None: ...


@pytest.fixture
def tokens(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[EnvironmentCredentials]:
    """The VM's paths, nothing on them yet, and the token file as igni's credentials."""
    monkeypatch.setenv("IGNI_RUN_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("IGNI_VM_CREDENTIAL_FILE", str(tmp_path / "vol" / "vm-credential"))
    monkeypatch.setenv(EnvironmentCredentials.TOKEN_FILE_ENV, str(tmp_path / "run" / "token"))
    monkeypatch.delenv(EnvironmentCredentials.EMAIL_ENV, raising=False)
    (tmp_path / "run").mkdir()
    (tmp_path / "vol").mkdir()
    # The model catalogue and the group's pack, read once the VM is signed in.
    monkeypatch.setattr(
        "httpx.Client",
        lambda **_: _REAL_CLIENT(
            transport=httpx.MockTransport(
                lambda _r: httpx.Response(200, json={"models": [{"id": "acme-large"}]})
            )
        ),
    )

    async def no_pack(_hydrator: GroupPackHydrator, _token: str, *, force: bool = False) -> bool:
        return False

    monkeypatch.setattr(GroupPackHydrator, "hydrate", no_pack)
    source = EnvironmentCredentials()
    layers.install(_TokenFileLayer(source))
    yield source
    layers.reset()


def _session(root: Path) -> Session:
    """A session as igni in the VM starts one: igni server named, no model, no token."""
    project = stub_project(root)
    config = project / CONFIG_DIR
    config.mkdir(parents=True, exist_ok=True)
    (config / "config.yaml").write_text(
        yaml.safe_dump({"code_index": {"enabled": False}, "knowledge": {"enabled": False}})
    )
    settings = SettingsLoader.load(project_dir=project)
    settings.api_url = SERVER
    settings.models.registry.clear()
    settings.models.default = ""
    return Session(settings=settings, project_dir=project)


async def test_a_window_on_a_persons_vm_is_told_who_is_signed_in(
    tmp_path: Path, tokens: EnvironmentCredentials
):
    session = _session(tmp_path / "project")
    settings = session.settings
    portal = PortalClient(api_url=SERVER)
    auth = AuthController(
        session=session,
        settings=settings,
        status_provider=MagicMock(),
        portal=portal,
        group_policy=GroupPolicySync(session=session, settings=settings, portal=portal),
        user_config_store=UserConfigStore(tmp_path / "user-config.yaml"),
        server_discovery=ServerDiscovery(),
    )
    router = SessionRouter(
        pool=SimpleNamespace(  # type: ignore[arg-type]
            runtimes=[
                SimpleNamespace(backend=SimpleNamespace(controllers=SimpleNamespace(auth=auth)))
            ]
        ),
        dirs=MagicMock(),
        wiring=MagicMock(),
        default_dispatcher=MagicMock(),
    )
    login = LoginCoordinator(backend=MagicMock(), push_bridge=MagicMock())

    def follow_sign_in() -> None:
        router.follow_sign_in(settings.api_url, settings.portal_url or "")

    # As the backend wires them (``BackendApp._assemble``).
    login.on_signed_in(follow_sign_in)
    guest = GuestCredential(tokens, after_wake=_after_wake)
    guest.open(
        ProducerEnv.parse("IGNI_PRODUCER=person:u-ada\nIGNI_ORG=org-acme"),
        lambda: SERVER,
        transport=_Transport(),  # type: ignore[arg-type]
        moved=lambda: None,
        signed_in=login.notify_signed_in,
        renewed=follow_sign_in,
    )
    igni = Igni()
    assert guest.keeper is not None
    guest.keeper._exchange = VmCredentialExchange(
        lambda: SERVER, transport=httpx.MockTransport(igni.handle)
    )
    guest.serve(RestoreWatch(tmp_path / "run" / "restored", watch=False))
    status = ContextController(
        session=session,
        settings=settings,
        pending_store=PendingMessageStore(tmp_path / "pending.db"),
        models=ModelRegistry(settings),
        pack_meta=PackMetaStore(GroupPolicyLayout(root=tmp_path / "gp")),
    )
    try:
        for _ in range(100):
            if guest.keeper.state is CredentialState.NEEDS_SIGN_IN:
                break
            await asyncio.sleep(0.01)
        before = status.get_status()
        assert not before.cloud_connected and before.cloud_email == "", "nobody signed in yet"

        await guest.sign_in(SESSION, "org-acme")  # the gateway, as the person connects

        after = status.get_status()
        assert after.cloud_connected
        assert after.cloud_email == ADA, "the window names her, and shows no sign-in wall"
    finally:
        auth._group_policy.stop_polling()
        await guest.stop()
