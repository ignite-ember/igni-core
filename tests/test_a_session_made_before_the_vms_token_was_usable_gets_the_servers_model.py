"""A session made before the VM's token was usable gets igni server's model (live Auto proof, 2026-12-11).

A session made in the second before igni's cloud model discovery ran —
the VM's token not yet written, or still the one from before a restart,
which igni server refused (401) — asked once, at its making, and got
nothing. The sign-in that followed brought the model to the sessions the
pool held then, not to one still being made, so every turn in it waited
15 s for a list that never came and failed "No model configured". Now the
turn's wait asks igni server itself, with the token on disk now, and the
session takes the model, and the token, as soon as the server gives them.
"""

from __future__ import annotations

import contextlib
import json
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

from igni_core.backend.model_list_wait import ModelListWait
from igni_core.backend.run_controller import RunController
from igni_core.core.layer import Layer, layers
from tests.session_factory import build_session

API = "https://igni.example"
_REAL_CLIENT = httpx.Client


class ServerModelsLayer(Layer):
    name = "server-models"

    def waits_for_server_models(self) -> bool:
        return True


@pytest.fixture(autouse=True)
def cloud(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(ModelListWait, "POLL_S", 0.01)
    monkeypatch.setattr(ModelListWait, "FETCH_EVERY_S", 0.05)
    monkeypatch.setattr(ModelListWait, "LIMIT_S", 1.0)
    layers.install(ServerModelsLayer())
    try:
        yield
    finally:
        layers.reset()


class Server:
    """igni server's model list: refused until the VM's token is usable."""

    def __init__(self, usable_after: int = 0) -> None:
        self.asked = 0
        self._usable_after = usable_after

    def offers(self) -> bool:
        self.asked += 1
        return self.asked > self._usable_after


class Session:
    """A session the sign-in fan-out missed: its registry fills only when it asks itself."""

    def __init__(self, server: Server) -> None:
        self.project_dir = Path("/tmp")
        self.session_id = "s1"
        self.settings = SimpleNamespace(models=SimpleNamespace(registry={}))
        self.startup = SimpleNamespace(ensure_mcp=self._ensure_mcp)
        self.teams_read: list[bool] = []
        self._server = server

    async def _ensure_mcp(self) -> None:
        return None

    async def fetch_server_models(self) -> bool:
        if not self._server.offers():
            raise httpx.HTTPStatusError("401", request=MagicMock(), response=MagicMock())
        self.settings.models.registry["fake-1"] = object()
        return True

    @property
    def main_team(self) -> MagicMock:
        self.teams_read.append(bool(self.settings.models.registry))
        return MagicMock()

    async def refresh_group_for_step(self) -> None:
        return None


def _controller(session: Session) -> RunController:
    return RunController(
        session,  # type: ignore[arg-type]
        pending_store=MagicMock(),
        message_queue=None,
        stream_factory=MagicMock(),
        supervisor=MagicMock(),
        gate=SimpleNamespace(reason=""),
    )


async def _first_frame(run: RunController) -> None:
    with contextlib.suppress(Exception):
        await anext(run._run_locked("hello", None))


async def test_a_turn_in_a_session_the_sign_in_missed_runs_on_the_servers_model() -> None:
    session = Session(Server())

    started = time.monotonic()
    await _first_frame(_controller(session))

    assert session.teams_read == [True], "the team read has the server's model"
    assert time.monotonic() - started < 0.5


async def test_a_token_the_server_refuses_at_first_is_asked_again_until_it_is_usable() -> None:
    """After a restart: the token on disk is the old one until the VM renews it."""
    server = Server(usable_after=3)
    session = Session(server)

    await _first_frame(_controller(session))

    assert session.teams_read == [True]
    assert server.asked == 4


async def test_a_server_that_never_offers_a_model_still_ends_the_wait() -> None:
    server = Server(usable_after=10_000)
    session = Session(server)

    started = time.monotonic()
    await _first_frame(_controller(session))

    assert session.teams_read == [False], "the team without a model says why, as before"
    assert ModelListWait.LIMIT_S <= time.monotonic() - started < ModelListWait.LIMIT_S + 1.0
    assert server.asked >= 2


async def test_a_session_takes_the_servers_model_and_the_token_when_it_asks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = build_session(tmp_path)
    settings = session.settings
    settings.models.registry.clear()
    settings.models.default = ""
    settings.api_url = API
    team_before = session.main_team
    assert session.cloud_auth.access_token is None, "made before the token was written"
    Path(settings.auth.credentials_file).write_text(
        json.dumps({"access_token": "tok", "email": "a@b.test"})
    )
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"models": [{"id": "fake-1"}]})

    monkeypatch.setattr(
        "httpx.Client", lambda **_: _REAL_CLIENT(transport=httpx.MockTransport(respond))
    )

    assert await session.fetch_server_models() is True

    assert requests[0].headers["Authorization"] == "Bearer tok"
    assert list(settings.models.registry) == ["fake-1"]
    assert settings.models.default == "fake-1"
    assert session.cloud_auth.access_token == "tok"
    assert session.main_team is not team_before, "the team is built again on the model"


async def test_a_session_whose_ask_gets_nothing_keeps_its_team(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = build_session(tmp_path)
    session.settings.models.registry.clear()
    session.settings.api_url = API
    team_before = session.main_team
    monkeypatch.setattr(
        "httpx.Client",
        lambda **_: _REAL_CLIENT(transport=httpx.MockTransport(lambda _r: httpx.Response(401))),
    )
    Path(session.settings.auth.credentials_file).write_text(json.dumps({"access_token": "old"}))

    assert await session.fetch_server_models() is False
    assert session.main_team is team_before


async def test_a_model_switch_in_such_a_session_waits_for_the_list_it_asks_for() -> None:
    from igni_core.backend.model_switcher import ModelSwitcher

    session = Session(Server())
    switcher = ModelSwitcher(session, session_prefs=MagicMock(), remembered=MagicMock())  # type: ignore[arg-type]

    assert await switcher._models.until_loaded() is True
    assert "fake-1" in session.settings.models.registry
