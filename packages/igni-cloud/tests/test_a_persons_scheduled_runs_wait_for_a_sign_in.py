"""A person's scheduled runs wait while their VM needs a sign-in, and say their use when they succeed.

``docs/CLOUD.md`` §9, ``igni_cloud/guest/scheduled_runs.py``. Against a
fake igni server: the hold follows the credential, every push says what
is pending and waiting (the gateway's cue to bind the VM with the
connected person's session), the sign-in carries its occasion, and each
exchange says what the VM was used for.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from igni_cloud.credentials import EnvironmentCredentials
from igni_cloud.guest.activity_file import ActivityFile
from igni_cloud.guest.binding import ProducerEnv
from igni_cloud.guest.contract import CloudGuest
from igni_cloud.guest.credential import CredentialState, VmCredentialExchange
from igni_cloud.guest.credential_use import CredentialUse
from igni_cloud.guest.paths import GuestPaths
from igni_cloud.guest.resume import RestoreWatch
from igni_cloud.guest.scheduled_runs import ScheduledRunHold
from igni_cloud.guest.sign_in import GuestCredential

from igni_core.backend.activity import Activity, ActivityState
from igni_core.core.scheduler.signals import SchedulerSignals
from igni_core.protocol import messages as msg
from igni_core.protocol.schemas.enums import PushChannel

SESSION = "the-persons-session"
PERSON = ProducerEnv.parse("IGNI_PRODUCER=person:u-ada\nIGNI_ORG=org1")
APP = ProducerEnv.parse("IGNI_PRODUCER=app:review-bot\nIGNI_ORG=org1")
#: One of Ada's further spaces (CORE-10): signed in with her session, naming it.
ADAS_SPACE = ProducerEnv.parse(
    "IGNI_PRODUCER=space:sp-2\nIGNI_PRODUCER_OWNER=person:u-ada\nIGNI_ORG=org1"
)


class FakeIgni:
    """``POST /v1/oauth/token`` with the VM grants: a sign-in issues, an exchange rotates."""

    def __init__(self) -> None:
        self.generation = 0
        self.revoked = False
        self.down = False
        self.grants: list[dict[str, str]] = []

    async def handle(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("no route", request=request)
        if request.url.path == VmCredentialExchange.ME_PATH:
            # Whose VM it is, asked with a sign-in's first token: not a grant.
            return httpx.Response(200, json={"user_id": "u-ada", "email": "ada@acme.example"})
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        self.grants.append(form)
        if form["grant_type"].endswith("vm-sign-in"):
            if form.get("subject_token") != SESSION:
                return httpx.Response(400, json={"error": "invalid_grant"})
            self.revoked = False
        elif self.revoked or form.get("vm_credential") != f"igvm1.org1.c.{self.generation}.s":
            return httpx.Response(
                400, json={"error": "invalid_grant", "error_description": "revoked"}
            )
        self.generation += 1
        return httpx.Response(
            200,
            json={
                "access_token": f"token-{self.generation}",
                "expires_in": 900,
                "vm_credential": f"igvm1.org1.c.{self.generation}.s",
            },
        )


class Transport:
    def __init__(self) -> None:
        self.sent: list[msg.Message] = []
        self.watchers: list[Any] = []
        self.clients = 0

    async def send(self, message: msg.Message) -> None:
        self.sent.append(message)

    def observe(self, observer: Any) -> None: ...

    @property
    def client_count(self) -> int:
        return self.clients

    def watch_connections(self, watcher: Any) -> None:
        self.watchers.append(watcher)

    def attach(self, client_id: str) -> None:
        self.clients += 1
        for watcher in self.watchers:
            watcher("attached", client_id)

    def pushes(self) -> list[dict[str, Any]]:
        return [
            m.payload
            for m in self.sent
            if isinstance(m, msg.PushNotification) and m.channel == PushChannel.VM_CREDENTIAL
        ]


async def _after_wake(*, burst: bool = True) -> None: ...


class Vm:
    """A guest's credential keeper against a fake igni server."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, bound: ProducerEnv = PERSON) -> None:
        self.igni = FakeIgni()
        transport = httpx.MockTransport(self.igni.handle)
        monkeypatch.setattr(
            "igni_cloud.guest.sign_in.VmCredentialExchange",
            lambda api_url: VmCredentialExchange(api_url, transport=transport),
        )
        self.transport = Transport()
        self.moved: list[int] = []
        self.guest = GuestCredential(EnvironmentCredentials(), after_wake=_after_wake)
        self.guest.open(
            bound,
            lambda: "https://igni.test",
            transport=self.transport,
            moved=lambda: self.moved.append(1),
        )
        self.guest.serve(RestoreWatch(Path("restored"), watch=False))

    @property
    def keeper(self):
        assert self.guest.keeper is not None
        return self.guest.keeper

    async def settle(self) -> None:
        for _ in range(20):
            await asyncio.sleep(0.01)

    async def signed_in(self) -> None:
        await self.settle()
        assert (await self.guest.sign_in(SESSION, "org1")).state is CredentialState.READY
        await self.settle()

    async def revoked(self) -> None:
        self.igni.revoked = True
        await self.keeper.refresh()
        assert self.keeper.state is CredentialState.NEEDS_SIGN_IN


@pytest.fixture(autouse=True)
def _guest_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(GuestPaths.RUN_DIR_ENV, str(tmp_path / "run"))
    monkeypatch.setenv(GuestPaths.VM_CREDENTIAL_ENV, str(tmp_path / "vol" / "vm-credential"))
    (tmp_path / "run").mkdir()
    (tmp_path / "vol").mkdir()


class TestTheHoldFollowsTheCredential:
    async def test_a_persons_runs_wait_until_the_vm_is_signed_in(self, monkeypatch):
        vm = Vm(monkeypatch)
        await vm.settle()
        held = SchedulerSignals.shared().held

        await vm.signed_in()

        assert held == ScheduledRunHold.REASON
        assert SchedulerSignals.shared().held == ""
        await vm.guest.stop()

    async def test_a_revocation_holds_them_again_and_a_new_sign_in_releases_them(self, monkeypatch):
        vm = Vm(monkeypatch)
        await vm.signed_in()
        released: list[int] = []
        SchedulerSignals.shared().on_release(lambda: released.append(1))

        await vm.revoked()
        held = SchedulerSignals.shared().held
        await vm.signed_in()

        assert held == ScheduledRunHold.REASON
        assert released == [1], "the scheduler is woken to run what waited"
        await vm.guest.stop()

    async def test_an_unreachable_server_keeps_them_held(self, monkeypatch):
        vm = Vm(monkeypatch)
        await vm.settle()
        vm.igni.down = True

        change = await vm.guest.sign_in(SESSION, "org1")

        assert change.state is CredentialState.UNREACHABLE
        assert SchedulerSignals.shared().held == ScheduledRunHold.REASON
        await vm.guest.stop()

    async def test_a_persons_further_spaces_runs_wait_for_her_sign_in_naming_it(self, monkeypatch):
        vm = Vm(monkeypatch, ADAS_SPACE)
        await vm.settle()
        held = SchedulerSignals.shared().held

        await vm.signed_in()

        assert held == ScheduledRunHold.REASON
        assert SchedulerSignals.shared().held == ""
        [sign_in] = [g for g in vm.igni.grants if g["grant_type"].endswith("vm-sign-in")]
        assert sign_in["space"] == "sp-2"
        await vm.guest.stop()

    async def test_an_apps_runs_are_never_held(self, monkeypatch):
        vm = Vm(monkeypatch, APP)
        await vm.settle()
        SchedulerSignals.shared().report(pending=True, waiting=0)

        assert vm.keeper.state is CredentialState.NEEDS_REISSUE
        assert SchedulerSignals.shared().held == ""
        assert vm.guest.waiting() == 0
        await vm.guest.stop()

    async def test_stopping_lets_them_go(self, monkeypatch):
        vm = Vm(monkeypatch)
        await vm.settle()

        await vm.guest.stop()

        assert SchedulerSignals.shared().held == ""

    def test_a_vm_with_nothing_to_keep_a_credential_with_lets_a_binds_hold_go(self):
        SchedulerSignals.shared().hold(ScheduledRunHold.REASON)
        guest = GuestCredential(EnvironmentCredentials(), after_wake=_after_wake)

        guest.open(PERSON, None, transport=Transport(), moved=lambda: None)

        assert SchedulerSignals.shared().held == ""


class TestThePushIsTheGatewaysCue:
    async def test_a_task_stored_while_a_sign_in_is_needed_is_pushed_again(self, monkeypatch):
        vm = Vm(monkeypatch)
        await vm.settle()
        before = list(vm.transport.pushes())

        SchedulerSignals.shared().report(pending=True, waiting=0)
        await vm.settle()

        assert before[-1]["scheduled"] is False
        assert vm.transport.pushes()[-1] == {
            "state": "needs_sign_in",
            "message": "no VM credential yet",
            "scheduled": True,
            "waiting": 0,
        }
        await vm.guest.stop()

    async def test_runs_waiting_after_a_revocation_are_counted_for_the_node_agent(
        self, monkeypatch
    ):
        vm = Vm(monkeypatch)
        await vm.signed_in()
        await vm.revoked()
        moved = len(vm.moved)

        SchedulerSignals.shared().report(pending=True, waiting=2)
        await vm.settle()

        assert vm.guest.waiting() == 2
        assert vm.transport.pushes()[-1]["waiting"] == 2
        assert len(vm.moved) == moved + 1, "activity.json is rewritten"
        await vm.guest.stop()

    async def test_once_released_nothing_waits_any_more(self, monkeypatch):
        vm = Vm(monkeypatch)
        await vm.settle()
        SchedulerSignals.shared().report(pending=True, waiting=2)

        await vm.signed_in()

        assert vm.guest.waiting() == 0
        await vm.guest.stop()

    async def test_an_apps_vm_says_nothing_waits_whatever_else_holds_the_scheduler(
        self, monkeypatch
    ):
        vm = Vm(monkeypatch, APP)
        await vm.settle()
        SchedulerSignals.shared().hold("something else")
        SchedulerSignals.shared().report(pending=True, waiting=2)

        assert vm.guest.waiting() == 0
        await vm.guest.stop()

    async def test_while_signed_in_a_new_task_pushes_nothing(self, monkeypatch):
        vm = Vm(monkeypatch)
        await vm.signed_in()
        pushed = len(vm.transport.pushes())

        SchedulerSignals.shared().report(pending=True, waiting=0)
        await vm.settle()

        assert len(vm.transport.pushes()) == pushed
        assert vm.guest.waiting() == 0
        await vm.guest.stop()

    async def test_a_late_client_hears_what_is_pending(self, monkeypatch):
        vm = Vm(monkeypatch)
        await vm.settle()
        SchedulerSignals.shared().report(pending=True, waiting=1)

        vm.transport.attach("ws-late")
        await vm.settle()

        late = [m for m in vm.transport.sent if isinstance(m, msg.PushNotification)][-1]
        assert late.to_client == "ws-late"
        assert (late.payload["scheduled"], late.payload["waiting"]) == (True, 1)
        await vm.guest.stop()

    async def test_the_activity_file_says_how_many_wait(self, tmp_path):
        idle = Activity(state=ActivityState.IDLE, suspendable=True)
        file = ActivityFile(
            tmp_path / "activity.json",
            activity=lambda: idle,
            clients=lambda: 0,
            credential=lambda: "needs_sign_in",
            waiting_on_sign_in=lambda: 3,
        )

        file.refresh(force=True)

        assert file.written is not None
        assert file.written.waiting_on_sign_in == 3
        assert '"waiting_on_sign_in":3' in (tmp_path / "activity.json").read_text()


class TestTheSignInSaysItsOccasion:
    async def test_the_gateways_bind_for_a_scheduled_task_names_it(self, monkeypatch):
        vm = Vm(monkeypatch)
        await vm.settle()

        await vm.guest.sign_in(SESSION, "org1", "scheduled_task")

        sign_in = [g for g in vm.igni.grants if g["grant_type"].endswith("vm-sign-in")][-1]
        assert sign_in["occasion"] == "scheduled_task"
        await vm.guest.stop()

    async def test_the_persons_own_names_none(self, monkeypatch):
        vm = Vm(monkeypatch)
        await vm.signed_in()

        sign_in = [g for g in vm.igni.grants if g["grant_type"].endswith("vm-sign-in")][-1]
        assert "occasion" not in sign_in
        await vm.guest.stop()

    async def test_the_answer_says_what_is_pending(self, monkeypatch):
        vm = Vm(monkeypatch)
        await vm.settle()
        SchedulerSignals.shared().report(pending=True, waiting=0)

        change = await vm.guest.sign_in(SESSION, "org1", "scheduled_task")

        assert (change.state, change.scheduled, change.waiting) == (CredentialState.READY, True, 0)
        await vm.guest.stop()


class TestEachExchangeSaysItsUse:
    def _uses(self, vm: Vm) -> list[str | None]:
        return [g.get("use") for g in vm.igni.grants if g["grant_type"].endswith("vm-credential")]

    async def test_a_successful_run_is_said_at_once(self, monkeypatch):
        vm = Vm(monkeypatch)
        await vm.signed_in()

        SchedulerSignals.shared().ran(True)
        await vm.settle()

        assert self._uses(vm) == ["scheduled_run"]
        await vm.guest.stop()

    async def test_a_failed_run_is_not_use(self, monkeypatch):
        vm = Vm(monkeypatch)
        await vm.signed_in()

        SchedulerSignals.shared().ran(False)
        await vm.settle()
        await vm.keeper.refresh()

        assert self._uses(vm) == ["none"]
        await vm.guest.stop()

    async def test_a_client_is_use_and_only_until_it_is_said(self, monkeypatch):
        vm = Vm(monkeypatch)
        await vm.signed_in()
        vm.transport.attach("ws-1")
        vm.transport.clients = 0

        await vm.keeper.refresh()
        await vm.keeper.refresh()

        assert self._uses(vm) == ["client", "none"]
        await vm.guest.stop()

    async def test_a_client_still_connected_is_use_at_every_renewal(self, monkeypatch):
        vm = Vm(monkeypatch)
        await vm.signed_in()
        vm.transport.attach("ws-1")

        await vm.keeper.refresh()
        await vm.keeper.refresh()

        assert self._uses(vm) == ["client", "client"]
        await vm.guest.stop()

    async def test_a_scheduled_run_outranks_a_client(self, monkeypatch):
        vm = Vm(monkeypatch)
        await vm.settle()
        vm.keeper.note_use(CredentialUse.SCHEDULED_RUN)
        vm.keeper.note_use(CredentialUse.CLIENT)

        assert vm.keeper.use_now() is CredentialUse.SCHEDULED_RUN
        await vm.guest.stop()

    async def test_a_use_not_heard_by_igni_server_is_said_again(self, monkeypatch):
        vm = Vm(monkeypatch)
        await vm.signed_in()
        vm.keeper.note_use(CredentialUse.SCHEDULED_RUN)
        vm.igni.down = True

        await vm.keeper.refresh()
        vm.igni.down = False
        await vm.keeper.refresh()

        assert self._uses(vm) == ["scheduled_run"], "said once igni server answered"
        assert vm.keeper.use_now() is CredentialUse.NONE
        await vm.guest.stop()

    async def test_a_run_ending_while_a_sign_in_is_needed_renews_nothing(self, monkeypatch):
        vm = Vm(monkeypatch)
        await vm.settle()

        SchedulerSignals.shared().ran(True)
        await vm.settle()

        assert self._uses(vm) == []
        await vm.guest.stop()


class TestBinding:
    class _Binding:
        def __init__(self, env: ProducerEnv) -> None:
            self.env = env
            self.path = Path("producer.env")

        def needed(self) -> bool:
            return True

        async def bind(self, _transport: Any) -> ProducerEnv:
            return self.env

    async def test_binding_to_a_person_holds_their_runs_before_the_scheduler_starts(self, tmp_path):
        guest = CloudGuest(GuestPaths.from_env(), binding=self._Binding(PERSON))  # type: ignore[arg-type]

        assert await guest.bind(None) is True

        assert SchedulerSignals.shared().held == ScheduledRunHold.REASON

    async def test_binding_to_a_persons_further_space_holds_its_runs(self, tmp_path):
        guest = CloudGuest(GuestPaths.from_env(), binding=self._Binding(ADAS_SPACE))  # type: ignore[arg-type]

        await guest.bind(None)

        assert SchedulerSignals.shared().held == ScheduledRunHold.REASON

    async def test_binding_to_an_app_holds_nothing(self, tmp_path):
        guest = CloudGuest(GuestPaths.from_env(), binding=self._Binding(APP))  # type: ignore[arg-type]

        await guest.bind(None)

        assert SchedulerSignals.shared().held == ""

    def test_a_malformed_producer_is_nobody_who_signs_in(self):
        assert ScheduledRunHold.for_person("person:u-ada") is True
        assert ScheduledRunHold.for_person("space:s1") is False
        assert ScheduledRunHold.for_person("nonsense") is False
