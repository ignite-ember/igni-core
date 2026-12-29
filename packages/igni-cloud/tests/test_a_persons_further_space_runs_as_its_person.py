"""A person's further space runs as its person (CORE-10).

igni server's ``service-identity.md`` §17.7: a person may have further
spaces, one VM each. The gateway writes ``IGNI_PRODUCER=space:<id>`` and
``IGNI_PRODUCER_OWNER=person:<user id>``; the VM signs in with the
person's own session, naming the space (``space=<id>``), and the token it
buys is that person's session for that space: ``sub`` the person,
``kind`` person, ``space`` the space's id and ``space_name`` its name.

So igni binds to such a space only on its person's session for that
space — not their own VM's session, not one for another of their spaces,
not anybody else's — while its rows stay the space's. It is signed in
and held for a sign-in as a person's VM is, not re-issued as an app's.
An app's space behaves as before.
"""

from __future__ import annotations

import base64
import json
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import pytest
from igni_cloud.credentials import EnvironmentCredentials
from igni_cloud.guest import ProducerBinding, ProducerEnv, TokenSpace
from igni_cloud.guest.credential import (
    CredentialFile,
    CredentialState,
    VmCredentialExchange,
    VmCredentials,
)
from igni_cloud.guest.scheduled_runs import ScheduledRunHold
from igni_cloud.producer import ProducerIncarnation, ProducerKind, ProducerRef

from igni_core.core.db.scope import Tenant

ORG = "org-acme"
PERSON = "person:u-ada"
SPACE = "space:sp-2"
GRANT = {
    "access_token": "token-1",
    "token_type": "Bearer",
    "expires_in": 900,
    "vm_credential": "credential-1",
}


def _jwt(**claims: Any) -> str:
    def part(value: bytes) -> str:
        return base64.urlsafe_b64encode(value).rstrip(b"=").decode()

    return f"{part(b'{}')}.{part(json.dumps(claims).encode())}.sig"


def _session(sub: str = "u-ada", **claims: Any) -> str:
    """A person's session, as igni server issues it."""
    return _jwt(sub=sub, kind="person", org=ORG, exp=int(time.time()) + 900, **claims)


#: Ada's session for her space sp-2: what its VM buys (§17.7).
FOR_THE_SPACE = _session(space="sp-2", space_name="Research")


@pytest.fixture
def cloud(cloud_layer: Any, monkeypatch) -> None:
    """The cloud layer, with nothing named yet: a warm base's igni."""
    for name in (
        "IGNI_DATABASE_URL",
        EnvironmentCredentials.TOKEN_FILE_ENV,
        EnvironmentCredentials.TOKEN_ENV,
        ProducerEnv.ORG_ENV,
        ProducerEnv.PRODUCER_ENV,
        ProducerRef.OWNER_ENV,
        ProducerIncarnation.ENV,
    ):
        monkeypatch.setenv(name, "")  # recorded, so put back as it was
        monkeypatch.delenv(name, raising=False)


def _attempt(tmp_path: Path, token: str, *, producer: str = SPACE, owner: str | None = PERSON):
    """Bind to what the gateway writes for ``producer``, with ``token`` in its VM."""
    token_file = tmp_path / "token"
    token_file.write_text(token)
    lines = [
        f"IGNI_ACCESS_TOKEN_FILE={token_file}",
        "IGNI_DATABASE_URL=sqlite:///x.db",
        f"IGNI_ORG={ORG}",
        f"IGNI_PRODUCER={producer}",
        # A space's incarnation is its own id.
        f"IGNI_PRODUCER_INCARNATION={producer.split(':', 1)[1]}",
    ]
    if owner is not None:
        lines.append(f"IGNI_PRODUCER_OWNER={owner}")
    path = tmp_path / "producer.env"
    path.write_text("\n".join(lines) + "\n")
    return ProducerBinding(path, environ={}).attempt()


# ── What kind of producer it is ───────────────────────────────────


def test_a_space_a_person_owns_is_theirs_and_attended():
    space = ProducerRef.parse(SPACE, owner=PERSON)
    assert (space.kind, space.id, space.owner) == (ProducerKind.SPACE, "sp-2", PERSON)
    assert space.persons_space
    assert space.signed_in_as == PERSON, "its VM holds the person's own session"
    assert not space.unattended, "the person signs it in, as they sign in their own VM"


def test_an_apps_space_and_a_person_sign_in_as_themselves():
    apps = ProducerRef.parse("space:s-42", owner="app:reporter")
    assert not apps.persons_space and apps.unattended
    assert apps.signed_in_as == "space:s-42", "an app's space holds its own token, as before"
    person = ProducerRef.parse(PERSON)
    assert not person.persons_space and person.signed_in_as == PERSON
    assert not ProducerRef.parse(SPACE).persons_space, "a space nobody owns is nobody's"


# ── Binding: the person's session, for this space ─────────────────


def test_a_persons_space_binds_on_their_session_for_it_and_keeps_its_own_rows(cloud, tmp_path):
    attempt = _attempt(tmp_path, FOR_THE_SPACE)
    assert attempt.bound, attempt.waiting_for
    assert attempt.tenant == Tenant(org=ORG, producer="space:sp-2@sp-2"), "the space's rows"
    assert attempt.env is not None and attempt.env.owner == PERSON


@pytest.mark.parametrize(
    ("token", "why"),
    [
        (_session(), "the person's own VM's session names no space"),
        (_session(space="sp-3", space_name="Other"), "a session for another of their spaces"),
        (_session(sub="u-eve", space="sp-2"), "somebody else's session"),
        (_jwt(sub="sp-2", kind="space", org=ORG), "a space's own token"),
    ],
)
def test_a_persons_space_waits_on_any_other_token(cloud, tmp_path, token: str, why: str):
    attempt = _attempt(tmp_path, token)
    assert not attempt.bound, why
    assert attempt.waiting_for


def test_the_wait_says_which_session_it_wants(cloud, tmp_path):
    attempt = _attempt(tmp_path, _session())
    assert attempt.waiting_for == f"the token to be {PERSON}'s session for space sp-2"


def test_a_persons_own_vm_waits_on_a_session_for_one_of_their_spaces(cloud, tmp_path):
    """The space's session is the space's: its requests are audited as the space's (§17.7)."""
    attempt = _attempt(tmp_path, FOR_THE_SPACE, producer=PERSON, owner=None)
    assert not attempt.bound
    assert attempt.waiting_for == f"the token to be {PERSON}'s own, not one for space sp-2"


def test_a_persons_own_vm_binds_on_their_own_session_as_before(cloud, tmp_path):
    attempt = _attempt(tmp_path, _session(), producer=PERSON, owner=None)
    assert attempt.bound and attempt.tenant == Tenant(org=ORG, producer=f"{PERSON}@u-ada")


def test_an_apps_space_binds_on_its_own_token_as_before(cloud, tmp_path):
    token = _jwt(sub="s-42", kind="space", org=ORG, exp=int(time.time()) + 600)
    attempt = _attempt(tmp_path, token, producer="space:s-42", owner="app:reporter")
    assert attempt.bound and attempt.tenant == Tenant(org=ORG, producer="space:s-42@s-42")


def test_the_token_names_the_space_it_is_for(cloud, monkeypatch):
    assert TokenSpace()() is None, "nobody signed in"
    monkeypatch.setenv(EnvironmentCredentials.TOKEN_ENV, _session())
    assert TokenSpace()() is None, "a person's own session"
    monkeypatch.setenv(EnvironmentCredentials.TOKEN_ENV, FOR_THE_SPACE)
    assert TokenSpace()() == "sp-2"


# ── Signing in, and runs waiting for a sign-in ────────────────────


def _keeper(tmp_path: Path, exchange: VmCredentialExchange, *, owner: str | None) -> VmCredentials:
    return VmCredentials(
        credential_file=CredentialFile(tmp_path / "vm-credential"),
        token_file=tmp_path / "token",
        exchange=exchange,
        producer=SPACE if owner != "app:reporter" else "space:s-42",
        owner=owner,
    )


def _exchange() -> tuple[VmCredentialExchange, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=GRANT)

    return VmCredentialExchange(
        lambda: "https://igni.test", transport=httpx.MockTransport(handle)
    ), seen


async def test_a_persons_space_signs_in_with_their_session_naming_the_space(tmp_path: Path):
    exchange, seen = _exchange()
    keeper = _keeper(tmp_path, exchange, owner=PERSON)
    await keeper.start()
    assert keeper.state is CredentialState.NEEDS_SIGN_IN, "a person signs it in"

    await keeper.sign_in("the-session", ORG)

    form = {k: v[0] for k, v in parse_qs(seen[0].content.decode()).items()}
    assert form == {
        "grant_type": VmCredentialExchange.SIGN_IN_GRANT,
        "subject_token": "the-session",
        "space": "sp-2",
        "organisation": ORG,
    }
    await keeper.stop()
    await exchange.aclose()


async def test_an_apps_space_still_needs_reissue_and_a_persons_vm_names_no_space(tmp_path: Path):
    apps = _keeper(
        tmp_path / "a", VmCredentialExchange(lambda: "https://igni.test"), owner="app:reporter"
    )
    await apps.start()
    assert apps.state is CredentialState.NEEDS_REISSUE
    assert apps.space is None
    await apps.stop()

    exchange, seen = _exchange()
    own = VmCredentials(
        credential_file=CredentialFile(tmp_path / "vm-credential"),
        token_file=tmp_path / "token",
        exchange=exchange,
        producer=PERSON,
    )
    await own.sign_in("the-session", ORG)
    assert "space" not in parse_qs(seen[0].content.decode()), "a person's own VM is no space"
    await exchange.aclose()


def test_a_persons_space_holds_its_scheduled_runs_for_a_sign_in():
    assert ScheduledRunHold.for_person(SPACE, owner=PERSON)
    assert not ScheduledRunHold.for_person("space:s-42", owner="app:reporter")
    assert ScheduledRunHold.for_person(PERSON)
