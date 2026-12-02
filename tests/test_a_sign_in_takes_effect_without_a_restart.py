"""A sign-in, a re-sign-in or a server choice takes effect at once, in every session.

The desktop app starts the backend before anybody signs in. The models a
session can run on come from igni server's catalogue, which used to be
read only when a session was built: signing in afterwards swapped the
credentials and rebuilt the agent on an empty registry, so every run said
no model was configured until igni was restarted. Signing in again did
not help either, and neither did a second session of the same process,
which kept its own settings and its own credentials.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
import yaml

from igni_core.backend import server_auth
from igni_core.backend.group_pack_hydrator import GroupPackHydrator
from igni_core.backend.group_policy_sync import GroupPolicySync
from igni_core.backend.login_coordinator import LoginCoordinator
from igni_core.backend.schemas_rpc import LoginResult
from igni_core.backend.server_auth import AuthController
from igni_core.backend.session_router import SessionRouter
from igni_core.core.auth.credentials import Credentials, CredentialsStore
from igni_core.core.auth.discovery import ServerDiscovery
from igni_core.core.auth.portal_client import PortalClient
from igni_core.core.config.models import ModelRegistry
from igni_core.core.config.null_model import NoModelConfigured
from igni_core.core.config.settings_loader import SettingsLoader
from igni_core.core.config.user_config_store import UserConfigStore
from igni_core.core.paths import CONFIG_DIR
from igni_core.core.session.cloud_catalog import CloudModelCatalog
from igni_core.core.session.core import Session
from tests.session_factory import stub_project

SERVER = "https://igni.acme.example"
_REAL_CLIENT = httpx.Client
#: When the readable tokens run out: well after the tests end.
_EXPIRES = int(time.time()) + 3600


class _Server:
    """igni server's model catalogue, whose models can change between calls."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *models: str) -> None:
        self.models = list(models)
        self.tokens: list[str] = []
        monkeypatch.setattr(
            "httpx.Client",
            lambda **_: _REAL_CLIENT(transport=httpx.MockTransport(self._answer)),
        )

    def _answer(self, request: httpx.Request) -> httpx.Response:
        assert str(request.url) == f"{SERVER}/v1/chat/models"
        self.tokens.append(request.headers["Authorization"])
        return httpx.Response(200, json={"models": [{"id": m} for m in self.models]})


def _signed_in_as(token: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The browser sign-in, which writes the token igni server issued."""

    class Fake:
        def __init__(self, portal: PortalClient, store: CredentialsStore, group_policy) -> None:
            self._store = store

        async def login(self, on_status) -> LoginResult:
            self._store.save(Credentials(access_token=token, email="ada@acme.example"))
            return LoginResult(ok=True, email="ada@acme.example")

    monkeypatch.setattr(server_auth, "BrowserSignIn", Fake)


def _session(root: Path) -> Session:
    """A session as the desktop app's backend starts one: no model of its own."""
    project = stub_project(root)
    config = project / CONFIG_DIR
    config.mkdir(parents=True, exist_ok=True)
    (config / "config.yaml").write_text(
        yaml.safe_dump({"code_index": {"enabled": False}, "knowledge": {"enabled": False}})
    )
    settings = SettingsLoader.load(project_dir=project)
    settings.models.registry.clear()
    settings.models.default = ""
    return Session(settings=settings, project_dir=project)


def _auth(session: Session, tmp_path: Path) -> AuthController:
    """The session's auth controller, wired the way the backend wires it."""
    settings = session.settings
    portal = PortalClient(api_url=settings.api_url, portal_url=settings.portal_url or None)
    return AuthController(
        session=session,
        settings=settings,
        status_provider=MagicMock(),
        portal=portal,
        group_policy=GroupPolicySync(session=session, settings=settings, portal=portal),
        user_config_store=UserConfigStore(tmp_path / "user-config.yaml"),
        server_discovery=ServerDiscovery(),
    )


def _runs_on(session: Session) -> Any:
    """The model the session's agent would call."""
    return session.main_team.model


def _polling(auth: AuthController) -> bool:
    return auth._group_policy.polling


def _packs(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The tokens the group's pack is asked for with."""
    asked: list[str] = []

    async def hydrate(_hydrator: GroupPackHydrator, token: str, *, force: bool = False) -> bool:
        asked.append(token)
        return False

    monkeypatch.setattr(GroupPackHydrator, "hydrate", hydrate)
    return asked


def _jwt(subject: str, generation: int) -> str:
    """A token igni server issued ``subject``, readable as a JWT."""
    claims = {"sub": subject, "org": "org-acme", "exp": _EXPIRES}
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"header.{payload}.sig{generation}"


def _token_written(token: str, session: Session) -> None:
    """The token, written where the session's credentials are read from."""
    store = CredentialsStore(session.settings.auth.credentials_file)
    store.save(Credentials(access_token=token))


@pytest.fixture
def stop_polling():
    """Stop every timer a test started."""
    started: list[AuthController] = []
    yield started.append
    for auth in started:
        auth._group_policy.stop_polling()


async def test_a_backend_started_signed_out_runs_on_the_servers_model_after_sign_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop_polling
) -> None:
    session = _session(tmp_path / "boot")
    assert isinstance(_runs_on(session), NoModelConfigured)
    auth = _auth(session, tmp_path)
    stop_polling(auth)
    server = _Server(monkeypatch, "acme-large", "acme-small")
    _signed_in_as("jwt-1", monkeypatch)

    assert not auth.set_server(SERVER).error
    assert (await auth.login()).ok

    assert list(session.settings.models.registry) == ["acme-large", "acme-small"]
    assert session.settings.models.default == "acme-large"
    assert ModelRegistry(session.settings).has_usable_model()
    assert not isinstance(_runs_on(session), NoModelConfigured)
    assert server.tokens == ["Bearer jwt-1"]


async def test_the_group_policy_timer_runs_after_a_sign_in_on_a_backend_started_signed_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop_polling
) -> None:
    session = _session(tmp_path / "boot")
    auth = _auth(session, tmp_path)
    stop_polling(auth)
    auth._group_policy.start()
    assert not _polling(auth)
    _Server(monkeypatch, "acme-large")
    _signed_in_as("jwt-1", monkeypatch)
    auth.set_server(SERVER)

    await auth.login()

    assert _polling(auth)


async def test_signing_in_again_reads_the_catalogue_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop_polling
) -> None:
    """Signed in already, on a catalogue that was empty then: the owner's re-login."""
    session = _session(tmp_path / "boot")
    auth = _auth(session, tmp_path)
    stop_polling(auth)
    server = _Server(monkeypatch)
    _signed_in_as("jwt-1", monkeypatch)
    auth.set_server(SERVER)
    await auth.login()
    assert isinstance(_runs_on(session), NoModelConfigured)

    server.models = ["foundry-gpt"]
    _signed_in_as("jwt-2", monkeypatch)
    await auth.login()

    assert session.settings.models.default == "foundry-gpt"
    assert not isinstance(_runs_on(session), NoModelConfigured)


async def test_a_second_session_of_the_process_takes_on_the_sign_in_and_the_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop_polling
) -> None:
    boot = _session(tmp_path / "boot")
    pooled = _session(tmp_path / "pooled")
    boot_auth, pooled_auth = _auth(boot, tmp_path), _auth(pooled, tmp_path)
    stop_polling(boot_auth)
    stop_polling(pooled_auth)
    runtimes = [
        SimpleNamespace(backend=SimpleNamespace(controllers=SimpleNamespace(auth=auth)))
        for auth in (boot_auth, pooled_auth)
    ]
    router = SessionRouter(
        pool=SimpleNamespace(runtimes=runtimes),  # type: ignore[arg-type]
        dirs=MagicMock(),
        wiring=MagicMock(),
        default_dispatcher=MagicMock(),
    )
    login = LoginCoordinator(backend=MagicMock(), push_bridge=MagicMock())
    login.on_server_chosen(router.follow_server)
    login.on_signed_in(
        lambda: router.follow_sign_in(boot.settings.api_url, boot.settings.portal_url or "")
    )
    server = _Server(monkeypatch, "acme-large")
    packs = _packs(monkeypatch)
    _signed_in_as("jwt-1", monkeypatch)

    choice = boot_auth.set_server(SERVER)
    login.notify_server_chosen(choice.api_url, choice.portal_url)
    await boot_auth.login()
    login.notify_signed_in()

    assert pooled.settings.api_url == SERVER
    assert pooled.cloud_auth.server_url == SERVER
    assert pooled.cloud_auth.access_token == "jwt-1"
    assert pooled.settings.models.default == "acme-large"
    assert not isinstance(_runs_on(pooled), NoModelConfigured)
    assert _polling(pooled_auth)
    # The session that signed in read the catalogue once, not again.
    assert server.tokens == ["Bearer jwt-1", "Bearer jwt-1"]
    # And the group's pack at once, not at the timer's first tick.
    await asyncio.sleep(0)
    assert packs == ["jwt-1"]


def _following(tmp_path: Path, stop_polling) -> tuple[Session, AuthController]:
    """A session started with no token, then the token written behind its back."""
    session = _session(tmp_path / "vm")
    session.settings.auth.credentials_file = str(tmp_path / "credentials.json")
    auth = _auth(session, tmp_path)
    stop_polling(auth)
    auth.set_server(SERVER)
    auth._group_policy.start()
    assert not _polling(auth)
    return session, auth


async def test_a_token_written_after_start_brings_the_models_and_the_group_pack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop_polling
) -> None:
    """The cloud VM: igni starts before its credential, then the token is written."""
    session, auth = _following(tmp_path, stop_polling)
    server = _Server(monkeypatch, "acme-large")
    packs = _packs(monkeypatch)
    _token_written(_jwt("app:reporter", 1), session)

    auth.follow_sign_in(SERVER, "")
    await asyncio.sleep(0)

    assert session.cloud_auth.access_token == _jwt("app:reporter", 1)
    assert session.settings.models.default == "acme-large"
    assert not isinstance(_runs_on(session), NoModelConfigured)
    assert server.tokens == [f"Bearer {_jwt('app:reporter', 1)}"]
    assert packs == [_jwt("app:reporter", 1)]
    assert _polling(auth)


async def test_a_renewed_token_is_taken_without_a_rebuild_or_a_catalogue_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop_polling
) -> None:
    session, auth = _following(tmp_path, stop_polling)
    server = _Server(monkeypatch, "acme-large")
    packs = _packs(monkeypatch)
    _token_written(_jwt("app:reporter", 1), session)
    auth.follow_sign_in(SERVER, "")
    team = session.main_team

    _token_written(_jwt("app:reporter", 2), session)
    auth.follow_sign_in(SERVER, "")

    assert session.cloud_auth.access_token == _jwt("app:reporter", 2)
    assert session.main_team is team
    assert server.tokens == [f"Bearer {_jwt('app:reporter', 1)}"]
    assert (await auth._group_policy.revalidate_for_new_dialogue()).error is None
    assert packs[-1] == _jwt("app:reporter", 2)


async def test_a_token_for_somebody_else_is_a_new_sign_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop_polling
) -> None:
    session, auth = _following(tmp_path, stop_polling)
    server = _Server(monkeypatch, "acme-large")
    _packs(monkeypatch)
    _token_written(_jwt("u-ada", 1), session)
    auth.follow_sign_in(SERVER, "")
    server.models = ["grace-model"]

    _token_written(_jwt("u-grace", 1), session)
    auth.follow_sign_in(SERVER, "")

    assert session.cloud_auth.access_token == _jwt("u-grace", 1)
    assert server.tokens[-1] == f"Bearer {_jwt('u-grace', 1)}"
    assert "grace-model" in session.settings.models.registry


async def test_unreadable_tokens_are_never_taken_for_a_renewal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop_polling
) -> None:
    session, auth = _following(tmp_path, stop_polling)
    server = _Server(monkeypatch, "acme-large")
    _packs(monkeypatch)
    _token_written("opaque-1", session)
    auth.follow_sign_in(SERVER, "")

    _token_written("opaque-2", session)
    auth.follow_sign_in(SERVER, "")

    assert server.tokens == ["Bearer opaque-1", "Bearer opaque-2"]


async def test_a_workspace_trust_change_keeps_the_servers_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop_polling
) -> None:
    session = _session(tmp_path / "boot")
    auth = _auth(session, tmp_path)
    stop_polling(auth)
    _Server(monkeypatch, "acme-large")
    _signed_in_as("jwt-1", monkeypatch)
    auth.set_server(SERVER)
    await auth.login()
    reloaded = session.settings.model_copy(deep=True)
    reloaded.models.registry.clear()
    reloaded.models.default = ""

    await session.apply_workspace_trust(reloaded)

    assert session.settings is reloaded
    assert reloaded.models.default == "acme-large"
    assert not isinstance(_runs_on(session), NoModelConfigured)


# ── why the catalogue is empty, said aloud ──────────────────────────


def _catalog(tmp_path: Path, token: str | None) -> CloudModelCatalog:
    session_settings = SettingsLoader.load(project_dir=tmp_path)
    session_settings.api_url = SERVER
    creds = tmp_path / "credentials.json"
    session_settings.auth.credentials_file = str(creds)
    if token is not None:
        CredentialsStore(str(creds)).save(Credentials(access_token=token))
    return CloudModelCatalog(session_settings)


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


def test_a_signed_in_catalogue_the_server_refuses_is_a_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(
        "httpx.Client",
        lambda **_: _REAL_CLIENT(transport=httpx.MockTransport(lambda _r: httpx.Response(403))),
    )

    with caplog.at_level(logging.DEBUG, logger="igni_core.core.session.cloud_catalog"):
        _catalog(tmp_path, "jwt-1").refresh()

    assert _warnings(caplog) == [
        "cloud_models: refresh skipped (reason=http_error, detail=HTTP 403)"
    ]


def test_a_server_that_lists_no_models_is_a_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _Server(monkeypatch)

    with caplog.at_level(logging.DEBUG, logger="igni_core.core.session.cloud_catalog"):
        _catalog(tmp_path, "jwt-1").refresh()

    assert _warnings(caplog) == [
        f"cloud_models: {SERVER} lists no models; nothing to run on until it serves one"
    ]


def test_a_signed_out_catalogue_stays_quiet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _Server(monkeypatch, "acme-large")

    with caplog.at_level(logging.DEBUG, logger="igni_core.core.session.cloud_catalog"):
        _catalog(tmp_path, None).refresh()

    assert _warnings(caplog) == []
