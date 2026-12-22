"""A host reads and switches a session's permission mode over RPC, without a slash command.

``get_permission_mode`` says the mode now (its wire value and the name igni's
window shows), the mode the session started in, the modes the organisation's
policy lets it take now, and who limits them. ``set_permission_mode`` switches
as the mode chip does, through the same coordinator, so the policy is never
loosened: a refused mode answers ``mode_refused`` with the reason, and a change
sends every window the ``permission_mode_changed`` push.

The session here is real (``scheduled_run_rig``); the request goes through the
dispatcher as a client's would.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from igni_core.backend.message_dispatcher import MessageDispatcher
from igni_core.backend.mode_refused import ModeRefusedError
from igni_core.backend.rpc_errors import code_of
from igni_core.backend.schemas_permission_mode import PermissionModeState
from igni_core.core.config.models import ModelRegistry
from igni_core.core.config.permission_eval.mode_policy import ModeFloor, ModePolicy
from igni_core.core.config.permission_eval.schemas import PermissionMode
from igni_core.extensions.host.members.permissions import PermissionMembers
from igni_core.protocol import messages as msg
from igni_core.protocol.schemas.rpc import RpcErrorCode
from tests.scheduled_run_rig import Brain, Rig, ScriptedModel, calm_safety_model


@pytest.fixture
async def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    brain = Brain()
    monkeypatch.setattr(ModelRegistry, "get_model", lambda self, name=None: ScriptedModel(brain))
    monkeypatch.setattr(ModelRegistry, "get_context_window", lambda self, name=None: 200_000)
    calm_safety_model(monkeypatch)
    rig = Rig(tmp_path)
    await rig.start()
    try:
        yield rig
    finally:
        await rig.stop()


async def _call(rig: Rig, method: str, args: dict[str, Any] | None = None) -> msg.RPCResponse:
    sent: list[msg.Message] = []

    class Transport:
        async def send(self, message: msg.Message) -> None:
            sent.append(message)

    runtime = rig.runtime(rig.backend.session_id)
    dispatcher = MessageDispatcher(
        backend=rig.backend,
        transport=Transport(),
        rpc_table=runtime.rpc_table,
        queue=[],
        login=None,
        extensions=None,
    )
    await dispatcher.dispatch(msg.RPCRequest(id="q", method=method, args=args or {}))
    (reply,) = [m for m in sent if isinstance(m, msg.RPCResponse)]
    return reply


def _limit(rig: Rig, policy: ModePolicy, monkeypatch: pytest.MonkeyPatch) -> None:
    modes = rig.backend.session.mode
    monkeypatch.setattr(type(modes), "policy", property(lambda self: policy))


async def test_the_mode_is_read_with_its_name_its_start_and_what_may_follow(rig: Rig) -> None:
    reply = await _call(rig, "get_permission_mode")

    assert reply.error is None
    state = PermissionModeState.model_validate(reply.result)
    assert (state.mode, state.label, state.started_in) == ("default", "Execute", "default")
    assert "bypassPermissions" in state.allowed and "plan" in state.allowed
    assert state.locked_by is None


def _told(rig: Rig) -> list[tuple[str, str]]:
    """The ``permission_mode_changed`` events the session broadcasts to its windows."""
    changes: list[tuple[str, str]] = []
    rig.backend.session.broadcast_bus.register(
        lambda e: (
            changes.append((e.previous.value, e.mode.value))
            if e.channel == "permission_mode_changed"
            else None
        )
    )
    return changes


async def test_a_switch_moves_the_mode_and_every_window_is_told(rig: Rig) -> None:
    changes = _told(rig)
    reply = await _call(rig, "set_permission_mode", {"mode": "bypassPermissions"})

    assert reply.error is None
    state = PermissionModeState.model_validate(reply.result)
    assert (state.mode, state.label, state.started_in) == ("bypassPermissions", "Auto", "default")
    assert rig.backend.session.permission_mode_value == "bypassPermissions"
    assert changes == [("default", "bypassPermissions")]

    back = PermissionModeState.model_validate((await _call(rig, "get_permission_mode")).result)
    assert back.mode == "bypassPermissions"


async def test_a_mode_the_group_forbids_is_refused_with_its_reason_and_nothing_moves(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _limit(
        rig,
        ModePolicy(allow_bypass=False, bypass_source=ModePolicy.GROUP),
        monkeypatch,
    )
    changes = _told(rig)

    reply = await _call(rig, "set_permission_mode", {"mode": "bypassPermissions"})

    assert reply.code == RpcErrorCode.MODE_REFUSED
    assert "permissions.allow_bypass: false" in (reply.error or "")
    assert not (reply.error or "").startswith("Error:")
    assert rig.backend.session.permission_mode_value == "default"
    assert changes == []
    state = PermissionModeState.model_validate((await _call(rig, "get_permission_mode")).result)
    assert "bypassPermissions" not in state.allowed and state.locked_by == "group"


async def test_an_organisation_floor_keeps_the_session_strict_and_says_who(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    _limit(
        rig,
        ModePolicy(floors=(ModeFloor(mode=PermissionMode.DEFAULT, source=ModePolicy.MANAGED),)),
        monkeypatch,
    )

    state = PermissionModeState.model_validate((await _call(rig, "get_permission_mode")).result)
    reply = await _call(rig, "set_permission_mode", {"mode": "acceptEdits"})

    assert state.locked_by == "organisation"
    assert "acceptEdits" not in state.allowed and "plan" in state.allowed
    assert reply.code == RpcErrorCode.MODE_REFUSED
    assert "managed settings" in (reply.error or "")
    assert (await _call(rig, "set_permission_mode", {"mode": "plan"})).error is None


async def test_an_unknown_mode_is_refused_naming_the_modes_there_are(rig: Rig) -> None:
    reply = await _call(rig, "set_permission_mode", {"mode": "yolo"})

    assert reply.code == RpcErrorCode.MODE_REFUSED
    assert "unknown permission mode 'yolo'" in (reply.error or "")


def test_the_refusal_is_a_code_of_its_own() -> None:
    assert code_of(ModeRefusedError("x")) is RpcErrorCode.MODE_REFUSED
    assert code_of(ValueError("x")) is RpcErrorCode.REFUSED


def test_every_mode_has_the_name_the_window_shows() -> None:
    assert set(PermissionModeState.LABELS) == set(PermissionMode)
    assert PermissionModeState.LABELS[PermissionMode.BYPASS_PERMISSIONS] == "Auto"


async def test_a_host_reads_and_sets_the_mode_through_its_members(rig: Rig) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    state = {
        "mode": "plan",
        "label": "Plan",
        "started_in": "default",
        "allowed": ["plan"],
        "locked_by": None,
    }

    class Host:
        pass

    members = PermissionMembers.__new__(PermissionMembers)

    async def rpc(method: Any, args: Any = None, *, c: Any) -> dict[str, Any]:
        calls.append((method.value, args.model_dump() if args is not None else {}))
        return state

    members.rpc = rpc  # type: ignore[method-assign]

    class C:
        params = {"mode": "plan"}

    read = await members.mode_state(C())  # type: ignore[arg-type]
    switched = await members.set_mode(C())  # type: ignore[arg-type]

    assert read.mode == switched.mode == "plan"
    assert calls == [("get_permission_mode", {}), ("set_permission_mode", {"mode": "plan"})]
