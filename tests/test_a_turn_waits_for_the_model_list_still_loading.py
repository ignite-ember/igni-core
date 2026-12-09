"""A turn that arrives while igni server's model list is still loading waits for it.

A cloud VM on a new profile serves before its first sign-in, and its
models come only from igni server, read once it is signed in. The first
message, sent a few seconds before that, read a team with no model and
failed with "No model configured". The turn now waits for the list,
bounded, and reads the team the list rebuilt; with no list in time it
runs as before and fails with the same message. The desktop never waits.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from igni_core.backend.model_list_wait import ModelListWait
from igni_core.backend.run_controller import RunController
from igni_core.core.layer import Layer, layers


class ServerModelsLayer(Layer):
    name = "server-models"

    def waits_for_server_models(self) -> bool:
        return True


@pytest.fixture
def cloud() -> Iterator[None]:
    layers.install(ServerModelsLayer())
    try:
        yield
    finally:
        layers.reset()


@pytest.fixture
def desktop() -> Iterator[None]:
    layers.install(Layer())
    try:
        yield
    finally:
        layers.reset()


@pytest.fixture(autouse=True)
def quick(monkeypatch) -> None:
    monkeypatch.setattr(ModelListWait, "POLL_S", 0.01)
    monkeypatch.setattr(ModelListWait, "LIMIT_S", 0.5)


class Session:
    """A session whose registry fills when igni server's list arrives; records what the turn read."""

    def __init__(self, registry: dict[str, Any] | None = None) -> None:
        self.project_dir = Path("/tmp")
        self.session_id = "s1"
        self.settings = SimpleNamespace(models=SimpleNamespace(registry=registry or {}))
        self.startup = SimpleNamespace(ensure_mcp=self._ensure_mcp)
        self.teams_read: list[bool] = []

    async def _ensure_mcp(self) -> None:
        return None

    def list_arrives(self) -> None:
        self.settings.models.registry["claude"] = object()

    @property
    def main_team(self) -> MagicMock:
        self.teams_read.append(bool(self.settings.models.registry))
        return MagicMock()

    async def refresh_group_for_step(self) -> None:
        """The group is already fresh here."""
        return None


def controller(session: Session) -> RunController:
    return RunController(
        session,  # type: ignore[arg-type]
        pending_store=MagicMock(),
        message_queue=None,
        stream_factory=MagicMock(),
        supervisor=MagicMock(),
        gate=SimpleNamespace(reason=""),
    )


async def first_frame(run: RunController) -> None:
    with contextlib.suppress(Exception):
        await anext(run._run_locked("hello", None))


async def test_a_turn_that_beats_the_list_reads_the_team_once_it_has_arrived(cloud) -> None:
    session = Session()
    loop = asyncio.get_running_loop()
    loop.call_later(0.1, session.list_arrives)
    await first_frame(controller(session))
    assert session.teams_read == [True]


async def test_with_no_list_in_time_the_turn_runs_as_before(cloud) -> None:
    session = Session()
    started = time.monotonic()
    await first_frame(controller(session))
    waited = time.monotonic() - started
    assert session.teams_read == [False], "the team without a model says why"
    assert ModelListWait.LIMIT_S <= waited < ModelListWait.LIMIT_S + 0.4


async def test_a_session_that_has_its_models_does_not_wait(cloud) -> None:
    session = Session({"claude": object()})
    started = time.monotonic()
    await first_frame(controller(session))
    assert session.teams_read == [True]
    assert time.monotonic() - started < 0.2


async def test_the_desktop_never_waits(desktop) -> None:
    session = Session()
    started = time.monotonic()
    await first_frame(controller(session))
    assert session.teams_read == [False]
    assert time.monotonic() - started < 0.2


async def test_the_wait_says_whether_the_list_came(cloud) -> None:
    session = Session()
    wait = ModelListWait(lambda: session.settings)  # type: ignore[arg-type,return-value]
    assert await wait.until_loaded() is False
    session.list_arrives()
    assert await wait.until_loaded() is True


async def test_the_desktop_s_wait_never_reads_the_settings(desktop) -> None:
    def unread() -> Any:
        raise AssertionError("the desktop does not look")

    assert await ModelListWait(unread).until_loaded() is True
