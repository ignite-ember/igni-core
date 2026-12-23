"""A cloud VM's profile says whether its people get its terminal and its files.

igni server signs the two values into the policy the VM reads. igni holds
every client to them, whichever way it reached the VM: the message gate
refuses the calls, the host model refuses an extension's page the same
members, and a terminal still open when the terminal is switched off is
closed. The agent's own tools, an extension's own process and attachments
are left alone, and so is a person's own computer, which has no profile.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from igni_core.backend import workspace_access_policy
from igni_core.backend.message_admission import MessageAdmission
from igni_core.backend.pool_replier import PoolReplier
from igni_core.backend.pool_rpcs import PoolRpcRouter, WorkspaceAccessRpc
from igni_core.backend.schemas_workspace_access import WorkspaceAccessAnswer
from igni_core.backend.workspace_access_watch import WorkspaceAccessWatch
from igni_core.core.auth.schemas import SignedInSession
from igni_core.core.config.group_policy.cache import GroupPolicyCache
from igni_core.core.config.group_policy.jws import PackClaims
from igni_core.core.config.group_policy.layout import GroupPolicyLayout
from igni_core.core.config.group_policy.trust import PackTrust
from igni_core.core.config.group_policy.verifier import AcceptedPack
from igni_core.core.config.managed_policy import ManagedPolicySource
from igni_core.core.config.organisation_policy import OrganisationPolicy
from igni_core.core.config.permission_eval.mode_policy import ModePolicy
from igni_core.core.layer import Layer, layers
from igni_core.core.sandbox_approvals.in_effect import ApprovalsInEffect
from igni_core.core.sandbox_approvals.user_modes import UserModes
from igni_core.core.workspace_access import WorkspaceAccess, WorkspaceAccessInEffect
from igni_core.extensions.host.caller import Caller
from igni_core.extensions.host.page_channel import PageChannel
from igni_core.extensions.host.wire import Reply
from igni_core.extensions.registry import ExtensionRegistry
from igni_core.extensions.rpc import ExtensionRpc
from igni_core.protocol import messages as msg
from igni_core.protocol.rpc import RpcMethod
from igni_core.protocol.schemas.enums import PushChannel
from igni_core.protocol.schemas.envelope import Standing
from tests.group_policy_signing import ISSUER, KEY, PERSON
from tests.terminal_helpers import Rig as TerminalRig
from tests.terminal_helpers import ScriptedSpawn, wait_until

BOTH = WorkspaceAccess(terminal=True, files=True)
NEITHER = WorkspaceAccess.closed()
FILES_ONLY = WorkspaceAccess(terminal=False, files=True)
TERMINAL_ONLY = WorkspaceAccess(terminal=True, files=False)

ATTACHMENT = "attachment:3f2a9c1b7d8e4f60a1b2c3d4e5f60718"

TERMINAL_CALLS = [
    RpcMethod.TERMINAL_OPEN,
    RpcMethod.TERMINAL_ATTACH,
    RpcMethod.TERMINAL_INPUT,
    RpcMethod.TERMINAL_RESIZE,
    RpcMethod.RUN_SHELL,
]
FILE_CALLS = [RpcMethod.READ_FILE, RpcMethod.READ_FILE_BYTES, RpcMethod.SEARCH_CODE]
LEFT_ALONE = [
    RpcMethod.TERMINAL_LIST,
    RpcMethod.TERMINAL_CLOSE,
    RpcMethod.COMPLETE_FILES,
    RpcMethod.LIST_DIRS,
    RpcMethod.UPLOAD_ATTACHMENT,
    RpcMethod.LIST_SESSIONS,
    RpcMethod.GET_WORKSPACE_ACCESS,
]


class _Vm(Layer):
    def runs_on_the_persons_computer(self) -> bool:
        return False


@pytest.fixture(autouse=True)
def _nothing_in_effect(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(ManagedPolicySource, "platform_path", staticmethod(lambda: None))
    monkeypatch.setattr(WorkspaceAccessInEffect, "_granted", None)
    vm, limits, modes = ApprovalsInEffect.vm(), ApprovalsInEffect.limits(), UserModes.current()
    yield
    ApprovalsInEffect.publish(vm, limits)
    UserModes.set(modes)


@pytest.fixture
def in_a_vm(monkeypatch: pytest.MonkeyPatch) -> None:
    layer = _Vm()
    monkeypatch.setattr(layers, "current", lambda: layer)


def _grant(access: WorkspaceAccess | None, *, allow_terminal: bool = True) -> None:
    ApprovalsInEffect.publish(None, ModePolicy(allow_terminal=allow_terminal))
    WorkspaceAccessInEffect.grant(access)


# ── What igni server signed ───────────────────────────────────────


def _session_token(kind: str | None) -> str:
    claims: dict[str, Any] = {"sub": PERSON, "org": "org-1", "exp": int(time.time()) + 3600}
    if kind is not None:
        claims["kind"] = kind
    return KEY.sign_claims(claims)


def _read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    policy: dict[str, Any] | None,
    kind: str | None = "person",
    subject: str = PERSON,
    **claims: Any,
) -> WorkspaceAccess:
    """What is in effect once igni read a pack igni server signed with these claims."""
    compact = KEY.sign_claims(
        {
            "iss": ISSUER,
            "sub": PERSON,
            "org": "org-1",
            "iat": int(time.time()),
            "version": 1,
            "token_use": PackClaims.USE,
            "policy": policy,
            **({"no_pack": True} if policy is None else {}),
            **claims,
        }
    )
    layout = GroupPolicyLayout.for_data_dir(tmp_path)
    GroupPolicyCache(layout).signed.store(
        AcceptedPack(pack=None, compact=compact, jwks=KEY.key_set, version=1)
    )
    trust = PackTrust(
        api_url=ISSUER,
        session=SignedInSession(subject=subject, org="org-1", token=_session_token(kind)),
    )
    monkeypatch.setattr(PackTrust, "from_settings", classmethod(lambda cls, settings: trust))
    OrganisationPolicy.refresh(_settings(tmp_path))
    return WorkspaceAccessInEffect.current()


def _settings(data_dir: Path) -> Any:
    return SimpleNamespace(storage=SimpleNamespace(data_dir=data_dir))


def _limits(**permissions: Any) -> dict[str, Any]:
    """A group's ``settings`` entry, as a pack carries it."""
    return {
        "kind": "settings",
        "entry_name": "limits",
        "content": json.dumps({"permissions": permissions}),
        "content_type": "json",
    }


@pytest.mark.usefixtures("in_a_vm")
class TestWhatIsSignedIsInEffect:
    @pytest.mark.parametrize("access", [BOTH, NEITHER, FILES_ONLY, TERMINAL_ONLY])
    @pytest.mark.parametrize("kind", ["person", "app"])
    def test_a_groups_pack_carries_them(self, tmp_path, monkeypatch, access, kind) -> None:
        policy = {"group_id": "g", "workspace": access.model_dump()}

        assert _read(tmp_path, monkeypatch, policy=policy, kind=kind) == access

    @pytest.mark.parametrize("access", [BOTH, NEITHER, FILES_ONLY, TERMINAL_ONLY])
    def test_a_signed_absence_carries_them_for_whoever_has_no_group(
        self, tmp_path, monkeypatch, access
    ) -> None:
        workspace = access.model_dump()

        assert _read(tmp_path, monkeypatch, policy=None, workspace=workspace) == access

    @pytest.mark.parametrize("value", ["yes", 1, [], True, "true"])
    @pytest.mark.parametrize("in_a_pack", [True, False])
    def test_what_is_not_an_object_opens_nothing(
        self, tmp_path, monkeypatch, value, in_a_pack
    ) -> None:
        if in_a_pack:
            read = _read(
                tmp_path, monkeypatch, policy={"group_id": "g", "workspace": value}, kind="person"
            )
        else:
            read = _read(tmp_path, monkeypatch, policy=None, workspace=value)

        assert read == NEITHER

    @pytest.mark.parametrize("value", ["true", 1, "on", {}, [True], None])
    def test_only_a_literal_true_opens_either(self, tmp_path, monkeypatch, value) -> None:
        workspace = {"terminal": value, "files": value}

        assert (
            _read(tmp_path, monkeypatch, policy={"group_id": "g", "workspace": workspace})
            == NEITHER
        )

    def test_a_pack_that_names_neither_value_leaves_the_defaults(
        self, tmp_path, monkeypatch
    ) -> None:
        policy = {"group_id": "g", "workspace": {}}

        assert _read(tmp_path, monkeypatch, policy=policy) == FILES_ONLY

    @pytest.mark.parametrize(
        ("kind", "expected"),
        [("person", BOTH), (None, BOTH), ("app", FILES_ONLY), ("extension", FILES_ONLY)],
    )
    @pytest.mark.parametrize("in_a_pack", [True, False])
    @pytest.mark.parametrize("null", [True, False])
    def test_an_older_igni_server_signs_neither(
        self, tmp_path, monkeypatch, kind, expected, in_a_pack, null
    ) -> None:
        given: dict[str, Any] = {"workspace": None} if null else {}
        if in_a_pack:
            read = _read(tmp_path, monkeypatch, policy={"group_id": "g", **given}, kind=kind)
        else:
            read = _read(tmp_path, monkeypatch, policy=None, kind=kind, **given)

        assert read == expected

    def test_nothing_is_open_before_a_policy_was_read(self) -> None:
        assert WorkspaceAccessInEffect.current() == NEITHER

    def test_the_terminal_waits_for_the_groups_own_limits(self) -> None:
        ApprovalsInEffect.publish(None, None)
        WorkspaceAccessInEffect.grant(BOTH)

        assert WorkspaceAccessInEffect.current() == FILES_ONLY

    def test_a_pack_signed_for_somebody_else_opens_nothing(self, tmp_path, monkeypatch) -> None:
        policy = {"group_id": "g", "workspace": BOTH.model_dump()}

        read = _read(tmp_path, monkeypatch, policy=policy, subject="somebody-else")

        assert read == NEITHER

    def test_a_groups_terminal_ban_wins_over_the_profile(self, tmp_path, monkeypatch) -> None:
        policy = {
            "group_id": "g",
            "workspace": BOTH.model_dump(),
            "entries": [_limits(allow_terminal=False)],
        }

        assert _read(tmp_path, monkeypatch, policy=policy) == FILES_ONLY

    def test_a_read_that_fails_keeps_the_values_read_last(self, tmp_path, monkeypatch) -> None:
        _read(tmp_path, monkeypatch, policy={"group_id": "g", "workspace": BOTH.model_dump()})
        stored = GroupPolicyLayout.for_data_dir(tmp_path).file(GroupPolicyLayout.SIGNED_PACK_FILE)
        stored.write_bytes(b"\xff\xfe not utf-8")

        OrganisationPolicy.refresh(_settings(tmp_path))

        assert WorkspaceAccessInEffect.current() == BOTH

    def test_a_pack_that_no_longer_verifies_closes_both(self, tmp_path, monkeypatch) -> None:
        _read(tmp_path, monkeypatch, policy={"group_id": "g", "workspace": BOTH.model_dump()})
        stored = GroupPolicyLayout.for_data_dir(tmp_path).file(GroupPolicyLayout.SIGNED_PACK_FILE)
        head, body, signature = stored.read_text().split(".")
        stored.write_text(f"{head}.{body}.{signature[::-1]}")

        OrganisationPolicy.refresh(_settings(tmp_path))

        assert WorkspaceAccessInEffect.current() == NEITHER


# ── The gate every client passes ──────────────────────────────────


def _gate() -> MessageAdmission:
    return MessageAdmission(ExtensionRpc(ExtensionRegistry()))


def _rpc(method: str, **args: Any) -> msg.RPCRequest:
    return msg.RPCRequest(method=method, args=args)


def _refused(method: str, **args: Any) -> str | None:
    refusal = _gate().refusal(_rpc(method, **args))
    return refusal.reason if refusal else None


@pytest.mark.usefixtures("in_a_vm")
class TestTheGate:
    @pytest.mark.parametrize("method", TERMINAL_CALLS)
    def test_the_terminal_calls_follow_the_terminal(self, method) -> None:
        _grant(FILES_ONLY)
        assert _refused(method) == f"{method}: the terminal is not available here"

        _grant(TERMINAL_ONLY)
        assert _refused(method) is None

    @pytest.mark.parametrize("method", FILE_CALLS)
    def test_the_file_calls_follow_the_files(self, method) -> None:
        _grant(TERMINAL_ONLY)
        assert _refused(method, path="src/app.py") == f"{method}: files are not available here"

        _grant(FILES_ONLY)
        assert _refused(method, path="src/app.py") is None

    @pytest.mark.parametrize("method", [*TERMINAL_CALLS, *FILE_CALLS])
    def test_everything_is_refused_until_a_policy_was_read(self, method) -> None:
        assert _refused(method) is not None

    @pytest.mark.parametrize("method", LEFT_ALONE)
    def test_what_opens_neither_is_left_alone(self, method) -> None:
        _grant(NEITHER)

        assert _refused(method) is None

    def test_an_attachment_stays_readable_and_nothing_that_only_looks_like_one(self) -> None:
        _grant(NEITHER)

        assert _refused(RpcMethod.READ_FILE_BYTES, path=ATTACHMENT) is None
        assert _refused(RpcMethod.READ_FILE, path=ATTACHMENT) is None
        for path in (
            f"{ATTACHMENT}/../../etc/passwd",
            f" {ATTACHMENT}",
            f"{ATTACHMENT}\n",
            f"/etc/passwd {ATTACHMENT}",
            "attachment:../../etc/passwd",
            [ATTACHMENT],
            None,
        ):
            assert _refused(RpcMethod.READ_FILE_BYTES, path=path) is not None, path
        assert _refused(RpcMethod.SEARCH_CODE, path=ATTACHMENT) is not None

    def test_a_message_that_is_not_a_call_is_admitted(self) -> None:
        _grant(NEITHER)

        assert _gate().refusal(msg.UserMessage(text="hi")) is None

    def test_the_refusal_names_nobody(self) -> None:
        _grant(NEITHER)

        for method in (*TERMINAL_CALLS, *FILE_CALLS):
            reason = _refused(method) or ""
            assert not any(word in reason for word in ("organisation", "group", "profile", "admin"))


class TestAPersonsOwnComputer:
    """No VM profile: only the group's ``allow_terminal``, where it always applied."""

    @pytest.mark.parametrize("method", [*TERMINAL_CALLS, *FILE_CALLS])
    @pytest.mark.parametrize("access", [None, NEITHER])
    def test_no_call_is_refused(self, method, access) -> None:
        _grant(access, allow_terminal=False)

        assert workspace_access_policy.refusal(_rpc(method, path="a.py")) is None

    def test_it_reports_the_groups_terminal_and_the_files(self) -> None:
        _grant(None)
        assert WorkspaceAccessInEffect.current() == BOTH
        _grant(None, allow_terminal=False)
        assert WorkspaceAccessInEffect.current() == FILES_ONLY

    async def test_an_open_terminal_outlives_a_ban(self, tmp_path) -> None:
        rig, watch = _watched(tmp_path)
        terminal_id = await rig.open()

        _grant(None, allow_terminal=False)
        await wait_until(lambda: bool(rig.wire.pushes(PushChannel.WORKSPACE_ACCESS_CHANGED)))

        assert await rig.listed() == [terminal_id]
        del watch


# ── An extension's page, and its process ──────────────────────────


class _Pushes:
    def host_signal(self, extension_id: str, message: Any) -> None:
        return None


class _Bus:
    def attach(self, extension_id: str, sink: Any) -> Any:
        return SimpleNamespace(extension_id=extension_id)


def _pages() -> tuple[PageChannel, list[tuple[str, Caller]]]:
    asked: list[tuple[str, Caller]] = []

    async def handle(request: Any, caller: Caller) -> Reply:
        asked.append((request.path, caller))
        return Reply.answered(request.id, "handled")

    return PageChannel(_Bus(), _Pushes(), handle), asked  # type: ignore[arg-type]


@pytest.mark.usefixtures("in_a_vm")
class TestAnExtensionsPage:
    @pytest.mark.parametrize(
        "member",
        ["processes.run", "workspace.read", "workspace.read_bytes", "workspace.search"],
    )
    async def test_it_is_refused_what_the_window_is(self, member) -> None:
        channel, asked = _pages()
        call = {"id": 1, "op": "call", "path": member, "params": {"path": "src/app.py"}}

        _grant(NEITHER)
        refused = await channel.answer("acme.one", call)
        _grant(BOTH)
        answered = await channel.answer("acme.one", call)

        assert refused.error is not None and "not available here" in refused.error.message
        assert answered.error is None
        assert [path for path, _ in asked] == [member]

    async def test_it_reads_an_attachment_and_everything_else_goes_on(self) -> None:
        channel, asked = _pages()
        _grant(NEITHER)

        for member, params in (
            ("workspace.read_bytes", {"path": ATTACHMENT}),
            ("chat.processing", {}),
        ):
            reply = await channel.answer(
                "acme.one", {"id": 1, "op": "call", "path": member, "params": params}
            )
            assert reply.error is None, member

        assert len(asked) == 2

    def test_every_member_named_is_one_the_host_model_publishes(self) -> None:
        shape = Path(__file__).parent.parent / "docs" / "host-schema.shape.json"
        published = {
            line.split(" ")[0].removeprefix("member:")
            for line in json.loads(shape.read_text())["members"]
        }

        assert set(workspace_access_policy.PAGE_MEMBERS) <= published


# ── A change while igni runs ──────────────────────────────────────


def _watched(tmp_path: Path) -> tuple[TerminalRig, WorkspaceAccessWatch]:
    rig = TerminalRig(tmp_path, spawn=ScriptedSpawn())
    watch = WorkspaceAccessWatch(
        loop=asyncio.get_running_loop(), terminals=rig.terminals, send=rig.wire.send
    )
    return rig, watch


@pytest.mark.usefixtures("in_a_vm")
class TestAChangeWhileIgniRuns:
    async def test_switching_the_terminal_off_closes_every_open_one(self, tmp_path) -> None:
        _grant(BOTH)
        rig, watch = _watched(tmp_path)
        mine = await rig.open(client="window-1", session="chat-1")
        theirs = await rig.open(client="window-2", session="chat-2")

        _grant(FILES_ONLY)
        await wait_until(lambda: len(rig.wire.pushes(PushChannel.TERMINAL_EXITED)) == 2)

        exited = {p.payload["terminal_id"] for p in rig.wire.pushes(PushChannel.TERMINAL_EXITED)}
        assert exited == {mine, theirs}
        assert await rig.listed() == []
        assert await rig.listed("window-2", "chat-2") == []
        assert len(rig.wire.pushes(PushChannel.WORKSPACE_ACCESS_CHANGED)) == 1
        del watch

    async def test_one_admitted_before_the_switch_is_refused_as_it_opens(self, tmp_path) -> None:
        rig, _watch = _watched(tmp_path)
        _grant(FILES_ONLY)

        answer = await rig.call(RpcMethod.TERMINAL_OPEN, {"cols": 80, "rows": 24})

        assert "not available here" in str(answer.error)

    async def test_a_group_ban_closes_them_too(self, tmp_path) -> None:
        _grant(BOTH)
        rig, watch = _watched(tmp_path)
        await rig.open()

        _grant(BOTH, allow_terminal=False)

        await wait_until(lambda: len(rig.wire.pushes(PushChannel.TERMINAL_EXITED)) == 1)
        del watch

    async def test_switching_the_files_off_leaves_the_terminals(self, tmp_path) -> None:
        _grant(BOTH)
        rig, watch = _watched(tmp_path)
        terminal_id = await rig.open()

        _grant(TERMINAL_ONLY)
        await wait_until(lambda: bool(rig.wire.pushes(PushChannel.WORKSPACE_ACCESS_CHANGED)))

        assert await rig.listed() == [terminal_id]
        del watch

    async def test_a_poll_that_changes_nothing_says_nothing(self, tmp_path) -> None:
        _grant(BOTH)
        rig, watch = _watched(tmp_path)
        terminal_id = await rig.open()

        for _ in range(3):
            _grant(BOTH)
        await asyncio.sleep(0.05)

        assert rig.wire.pushes(PushChannel.WORKSPACE_ACCESS_CHANGED) == []
        assert await rig.listed() == [terminal_id]
        del watch

    async def test_a_policy_read_on_another_thread_acts_on_ignis_loop(self, tmp_path) -> None:
        _grant(BOTH)
        rig, watch = _watched(tmp_path)
        await rig.open()

        reader = threading.Thread(target=_grant, args=(NEITHER,))
        reader.start()
        reader.join()

        await wait_until(lambda: len(rig.wire.pushes(PushChannel.TERMINAL_EXITED)) == 1)
        await wait_until(lambda: len(rig.wire.pushes(PushChannel.WORKSPACE_ACCESS_CHANGED)) == 1)
        del watch

    async def test_one_listener_that_fails_does_not_keep_it_from_the_others(self, tmp_path) -> None:
        class Broken:
            def access_read(self) -> None:
                raise RuntimeError("no")

        broken = Broken()
        WorkspaceAccessInEffect.listen(broken)
        _grant(BOTH)
        rig, watch = _watched(tmp_path)
        await rig.open()

        _grant(NEITHER)

        await wait_until(lambda: len(rig.wire.pushes(PushChannel.TERMINAL_EXITED)) == 1)
        del watch, broken


def test_a_watch_whose_loop_has_ended_is_passed_over(tmp_path, in_a_vm) -> None:
    async def build() -> WorkspaceAccessWatch:
        return _watched(tmp_path)[1]

    watch = asyncio.run(build())

    _grant(NEITHER)

    assert WorkspaceAccessInEffect.current() == NEITHER
    del watch


# ── What a client is told ─────────────────────────────────────────


async def _asked(tmp_path: Path, standing: Standing = Standing.WINDOW) -> WorkspaceAccessAnswer:
    rig, watch = _watched(tmp_path)
    router = PoolRpcRouter(PoolReplier(rig.wire))  # type: ignore[arg-type]
    router.mount(WorkspaceAccessRpc(watch))
    request = msg.RPCRequest(id="q", method=RpcMethod.GET_WORKSPACE_ACCESS, args={})
    request.mark_from("window-1", standing)
    await router.handle(request)
    (reply,) = rig.wire.responses("q")
    assert reply.error is None, reply.error
    return WorkspaceAccessAnswer.model_validate(reply.result)


class TestWhatAClientIsTold:
    @pytest.mark.parametrize("access", [BOTH, NEITHER, FILES_ONLY, TERMINAL_ONLY])
    async def test_in_a_vm_what_its_profile_grants(self, tmp_path, in_a_vm, access) -> None:
        _grant(access)

        assert await _asked(tmp_path) == WorkspaceAccessAnswer(
            terminal=access.terminal, files=access.files, vm=True
        )

    async def test_on_a_persons_computer_that_no_profile_decides(self, tmp_path) -> None:
        _grant(None)

        assert await _asked(tmp_path) == WorkspaceAccessAnswer(terminal=True, files=True, vm=False)

    async def test_a_program_on_a_persons_igni_is_told_it_gets_no_terminal(self, tmp_path) -> None:
        _grant(None)

        answer = await _asked(tmp_path, standing=Standing.PROGRAM)

        assert (answer.terminal, answer.vm) == (False, False)
