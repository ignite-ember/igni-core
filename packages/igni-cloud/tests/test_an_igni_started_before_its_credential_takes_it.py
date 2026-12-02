"""An igni that started before its VM's credential takes it when it comes, and every renewal.

``docs/CLOUD.md`` §9. An app's VM is made before the node agent writes the
app's credential to the volume, so igni starts with no token: the model
catalogue and the group's pack were read once, with none, and never again,
and the session kept the empty credentials it loaded at start. It ran on
no model until igni was restarted. The token written from the credential,
and each renewal of it, now reaches every session the way a desktop
sign-in does.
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
    CredentialState,
    VmCredentialExchange,
    VmCredentials,
)
from igni_cloud.guest.resume import RestoreWatch
from igni_cloud.guest.sign_in import GuestCredential

from igni_core.backend.group_pack_hydrator import GroupPackHydrator
from igni_core.backend.group_policy_sync import GroupPolicySync
from igni_core.backend.login_coordinator import LoginCoordinator
from igni_core.backend.server_auth import AuthController
from igni_core.backend.session_router import SessionRouter
from igni_core.core.auth.credentials import CredentialSource
from igni_core.core.auth.discovery import ServerDiscovery
from igni_core.core.auth.portal_client import PortalClient
from igni_core.core.config.null_model import NoModelConfigured
from igni_core.core.config.settings_loader import SettingsLoader
from igni_core.core.config.user_config_store import UserConfigStore
from igni_core.core.layer import Layer, layers
from igni_core.core.paths import CONFIG_DIR
from igni_core.core.session.core import Session
from tests.session_factory import stub_project

SERVER = "https://igni.acme.example"
APP = ProducerEnv.parse("IGNI_PRODUCER=app:reporter\nIGNI_ORG=org-acme")
_REAL_CLIENT = httpx.Client
#: When the tokens of a test run out: well after it ends.
_EXPIRES = int(time.time()) + 3600


def _jwt(generation: int) -> str:
    """An access token igni server issues the app: the same subject every time."""
    claims = {"sub": "app:reporter", "org": "org-acme", "kind": "app", "exp": _EXPIRES}
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"header.{payload}.sig{generation}"


class _Igni:
    """igni server: the VM grant, the model catalogue and the group's pack."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.generation = 0
        self.credential = "igvm1.org.app.0.secret"
        self.catalogue: list[str] = []
        self.packs: list[str] = []
        monkeypatch.setattr(
            "httpx.Client",
            lambda **_: _REAL_CLIENT(transport=httpx.MockTransport(self._models)),
        )

        async def pack(_hydrator: GroupPackHydrator, token: str, *, force: bool = False) -> bool:
            self.packs.append(token)
            return False

        monkeypatch.setattr(GroupPackHydrator, "hydrate", pack)

    def _models(self, request: httpx.Request) -> httpx.Response:
        assert str(request.url) == f"{SERVER}/v1/chat/models"
        self.catalogue.append(request.headers["Authorization"])
        return httpx.Response(200, json={"models": [{"id": "acme-large"}]})

    async def grant(self, request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        assert form["vm_credential"] == self.credential
        self.generation += 1
        self.credential = f"igvm1.org.app.{self.generation}.secret"
        return httpx.Response(
            200,
            json={
                "access_token": _jwt(self.generation),
                "expires_in": 900,
                "vm_credential": self.credential,
            },
        )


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
    (tmp_path / "run").mkdir()
    (tmp_path / "vol").mkdir()
    monkeypatch.setattr(VmCredentials, "FILE_POLL_SECONDS", 0.02)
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


class _VmBackend:
    """The backend as it serves in the VM: one session, its pool, the guest's keeper."""

    def __init__(self, tmp_path: Path, tokens: EnvironmentCredentials, igni: _Igni) -> None:
        self.session = session = _session(tmp_path / "project")
        settings = session.settings
        portal = PortalClient(api_url=SERVER)
        self.auth = AuthController(
            session=session,
            settings=settings,
            status_provider=MagicMock(),
            portal=portal,
            group_policy=GroupPolicySync(session=session, settings=settings, portal=portal),
            user_config_store=UserConfigStore(tmp_path / "user-config.yaml"),
            server_discovery=ServerDiscovery(),
        )
        runtime = SimpleNamespace(
            backend=SimpleNamespace(controllers=SimpleNamespace(auth=self.auth))
        )
        router = SessionRouter(
            pool=SimpleNamespace(runtimes=[runtime]),  # type: ignore[arg-type]
            dirs=MagicMock(),
            wiring=MagicMock(),
            default_dispatcher=MagicMock(),
        )
        login = LoginCoordinator(backend=MagicMock(), push_bridge=MagicMock())

        def follow_sign_in() -> None:
            router.follow_sign_in(settings.api_url, settings.portal_url or "")

        # As the backend wires them (``BackendApp._assemble``).
        login.on_signed_in(follow_sign_in)
        self.auth._group_policy.start()
        self.guest = GuestCredential(tokens, after_wake=_after_wake)
        self.guest.open(
            APP,
            lambda: SERVER,
            transport=_Transport(),  # type: ignore[arg-type]
            moved=lambda: None,
            signed_in=login.notify_signed_in,
            renewed=follow_sign_in,
        )
        assert self.guest.keeper is not None
        self.guest.keeper._exchange = VmCredentialExchange(
            lambda: SERVER, transport=httpx.MockTransport(igni.grant)
        )

    @property
    def keeper(self) -> VmCredentials:
        assert self.guest.keeper is not None
        return self.guest.keeper

    async def stop(self) -> None:
        self.auth._group_policy.stop_polling()
        await self.guest.stop()


async def _until(condition: Any) -> None:
    for _ in range(300):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("never happened")


@pytest.fixture
def igni(monkeypatch: pytest.MonkeyPatch) -> _Igni:
    return _Igni(monkeypatch)


@pytest.fixture
async def vm(tmp_path: Path, tokens: EnvironmentCredentials, igni: _Igni) -> Any:
    running = _VmBackend(tmp_path, tokens, igni)
    yield running
    await running.stop()


async def test_an_igni_started_before_its_credential_runs_on_the_servers_model_once_it_comes(
    tmp_path: Path, vm: _VmBackend, igni: _Igni
) -> None:
    vm.guest.serve(RestoreWatch(tmp_path / "run" / "restored", watch=False))
    await _until(lambda: vm.keeper.state is CredentialState.NEEDS_REISSUE)
    assert isinstance(vm.session.main_team.model, NoModelConfigured)
    assert igni.packs == [], "nothing to ask the group with"

    (tmp_path / "vol" / "vm-credential").write_text(igni.credential)  # the node agent, late
    await _until(lambda: igni.packs)

    assert vm.session.cloud_auth.access_token == _jwt(1)
    assert vm.session.settings.models.default == "acme-large"
    assert not isinstance(vm.session.main_team.model, NoModelConfigured)
    assert igni.catalogue == [f"Bearer {_jwt(1)}"]
    assert igni.packs == [_jwt(1)], "the group's pack, at once"
    assert vm.auth._group_policy.polling


async def test_a_renewed_token_is_the_one_every_session_sends(
    tmp_path: Path, vm: _VmBackend, igni: _Igni
) -> None:
    (tmp_path / "vol" / "vm-credential").write_text(igni.credential)
    vm.guest.serve(RestoreWatch(tmp_path / "run" / "restored", watch=False))
    await _until(lambda: igni.packs)
    team = vm.session.main_team

    await vm.keeper.refresh()

    assert vm.session.cloud_auth.access_token == _jwt(2)
    assert vm.session.cloud_auth.connected
    assert (await vm.auth._group_policy.revalidate_for_new_dialogue()).error is None
    assert igni.packs[-1] == _jwt(2), "the group is asked with the renewed token"
    assert igni.catalogue == [f"Bearer {_jwt(1)}"], "the same sign-in: the catalogue stands"
    assert vm.session.main_team is team, "nothing rebuilt for a renewal"
