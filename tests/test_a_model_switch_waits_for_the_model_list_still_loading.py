"""A model switch that arrives while igni server's model list is still loading waits for it.

A cloud VM's first start reads its models from igni server a few seconds
after it serves. A ``switch_model`` sent before then was refused with
"Unknown model: 'claude-sonnet-5-5'. Available:" and an empty list; sent
again it worked. The switch now waits for the list, bounded, as a turn
does (``ModelListWait``); the desktop never waits.

After a VM restart the list can take longer than the wait (customer B5:
an ``ensured`` VM, a minute before its sign-in brought the models). The
switch then said the model was unknown against an empty list; it now
fails with ``not_ready`` and says the list is not there yet, nothing
switched, so a client knows to ask again.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path

import pytest

from igni_core.backend.message_dispatcher import MessageDispatcher
from igni_core.backend.model_list_not_loaded import ModelListNotLoadedError
from igni_core.backend.model_list_wait import ModelListWait
from igni_core.backend.model_switcher import ModelSwitcher
from igni_core.backend.rpc_errors import code_of
from igni_core.backend.schemas_model import ModelSwitchResult
from igni_core.core.config.model_entry import ModelRegistryEntry
from igni_core.core.config.schemas.models import ModelsConfig
from igni_core.core.config.user_config_store import UserConfigStore
from igni_core.core.layer import Layer, layers
from igni_core.core.session.client_state import ClientStateStore
from igni_core.core.session.remembered_model import RememberedModel
from igni_core.core.session.session_preferences import SessionPreferencesStore
from igni_core.protocol import messages as msg
from igni_core.protocol.schemas.rpc import RpcErrorCode

MODEL = "claude-sonnet-5-5"


class _ServerModels(Layer):
    name = "server-models"

    def waits_for_server_models(self) -> bool:
        return True


class _Settings:
    def __init__(self) -> None:
        self.models = ModelsConfig(default="", registry={})


class _Session:
    session_id = "s-1"

    def __init__(self) -> None:
        self.settings = _Settings()

    def set_default_model(self, model_name: str) -> ModelSwitchResult:
        registry = self.settings.models.registry
        if model_name not in registry:
            return ModelSwitchResult(ok=False, model_name=model_name, available=list(registry))
        self.settings.models.default = model_name
        return ModelSwitchResult(ok=True, model_name=model_name)

    def list_arrives(self) -> None:
        self.settings.models.registry[MODEL] = ModelRegistryEntry(model_id=MODEL)


@pytest.fixture(autouse=True)
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ModelListWait, "POLL_S", 0.01)
    monkeypatch.setattr(ModelListWait, "LIMIT_S", 0.5)


@pytest.fixture
def cloud() -> Iterator[None]:
    layers.install(_ServerModels())
    try:
        yield
    finally:
        layers.reset()


def _switcher(session: _Session, tmp_path: Path) -> ModelSwitcher:
    remembered = RememberedModel(
        session.settings,  # type: ignore[arg-type]
        UserConfigStore(tmp_path / "config.yaml"),
        ClientStateStore(tmp_path / "igni.db"),
    )
    return ModelSwitcher(session, SessionPreferencesStore(tmp_path / "state.db"), remembered)  # type: ignore[arg-type]


async def _arrives_after(session: _Session, delay: float) -> None:
    await asyncio.sleep(delay)
    session.list_arrives()


async def test_a_switch_before_the_list_loads_waits_and_switches(cloud, tmp_path: Path) -> None:
    session = _Session()
    switcher = _switcher(session, tmp_path)

    arriving = asyncio.create_task(_arrives_after(session, 0.05))
    reply = await switcher.switch_once_listed(MODEL)
    await arriving

    assert isinstance(reply, msg.Info), reply
    assert session.settings.models.default == MODEL


async def test_with_no_list_in_time_the_switch_says_the_list_is_not_there_yet(
    cloud, tmp_path: Path
) -> None:
    session = _Session()

    with pytest.raises(ModelListNotLoadedError) as raised:
        await _switcher(session, tmp_path).switch_once_listed(MODEL)

    assert str(raised.value) == (
        "the model list has not arrived from igni server yet; try again shortly"
    )
    assert "Unknown model" not in str(raised.value)
    assert session.settings.models.default == "", "nothing switched"


def test_the_call_fails_with_not_ready_a_client_can_branch_on() -> None:
    assert code_of(ModelListNotLoadedError()) is RpcErrorCode.NOT_READY


async def test_a_model_known_once_the_list_came_is_still_refused_when_unknown(
    cloud, tmp_path: Path
) -> None:
    session = _Session()
    session.list_arrives()

    reply = await _switcher(session, tmp_path).switch_once_listed("no-such-model")

    assert isinstance(reply, msg.Error)
    assert reply.text == f"Unknown model: 'no-such-model'. Available: {MODEL}"


class _Transport:
    def __init__(self) -> None:
        self.sent: list[msg.Message] = []

    async def send(self, message: msg.Message) -> None:
        self.sent.append(message)


class _SwitchingBackend:
    def __init__(self, switcher: ModelSwitcher) -> None:
        self._switcher = switcher

    async def switch_model(self, model_name: str) -> msg.Info | msg.Error:
        return await self._switcher.switch_once_listed(model_name)


async def test_the_model_switch_message_answers_the_same_words(cloud, tmp_path: Path) -> None:
    transport = _Transport()
    dispatcher = MessageDispatcher(
        backend=_SwitchingBackend(_switcher(_Session(), tmp_path)),  # type: ignore[arg-type]
        transport=transport,  # type: ignore[arg-type]
        rpc_table={},
        queue=[],  # type: ignore[arg-type]
        login=None,
    )

    await dispatcher.dispatch(msg.ModelSwitch(id="m-1", model_name=MODEL))

    (reply,) = transport.sent
    assert isinstance(reply, msg.Error)
    assert reply.id == "m-1"
    assert reply.text == ModelListNotLoadedError.MESSAGE


async def test_the_desktop_does_not_wait(tmp_path: Path) -> None:
    layers.install(Layer())
    try:
        session = _Session()
        arriving = asyncio.create_task(_arrives_after(session, 0.05))
        reply = await _switcher(session, tmp_path).switch_once_listed(MODEL)
        await arriving
    finally:
        layers.reset()

    assert isinstance(reply, msg.Error)
