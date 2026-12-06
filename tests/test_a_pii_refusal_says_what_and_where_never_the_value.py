"""The PII guardrail names what it found and where, never the value, and lets reserved names pass.

Customer issue B3: a prompt to a cloud igni carried a seed script's test
account, an address at ``interpipe.example`` (RFC 2606) and a dev password.
The run ended with ``run_error: Potential PII detected in input``: no kind,
no place, a refusal for a domain that is nobody's, and nothing to tell it
from a provider failure.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from agno.exceptions import InputCheckError
from agno.run.agent import RunErrorEvent, RunInput

from igni_core.core.config.models import ModelRegistry
from igni_core.core.config.schemas import GuardrailsConfig
from igni_core.core.config.settings import Settings
from igni_core.core.guardrails.person_message import PersonMessage
from igni_core.core.guardrails.pii import PIIGuardrail
from igni_core.core.session.agent_factory import create_guardrails
from igni_core.protocol import messages as msg
from igni_core.protocol.event_handlers import RunErrorHandler
from tests.test_a_message_sent_during_a_turn_is_read_after_it import Brain, Rig, ScriptedModel

REAL = "jane.doe@acme-corp.com"


def _pii():
    (hook,) = create_guardrails(Settings(guardrails=GuardrailsConfig(pii_detection=True)))
    return hook


def _refusal(content: str, person: str | None = None) -> InputCheckError:
    with pytest.raises(InputCheckError) as info:
        if person is None:
            _pii().check(RunInput(input_content=content))
        else:
            with PersonMessage.bound(person):
                _pii().check(RunInput(input_content=content))
    return info.value


@pytest.mark.parametrize(
    "address",
    [
        "admin@interpipe.example",
        "qa@example.com",
        "qa@mail.example.net",
        "qa@EXAMPLE.ORG",
        "dev@build.test",
        "nobody@host.invalid",
        "root@box.localhost",
        "seed@example",
    ],
)
def test_an_address_at_a_reserved_domain_passes(address: str) -> None:
    _pii().check(RunInput(input_content=f"login {address} with password Passw0rd!"))


@pytest.mark.asyncio
async def test_reserved_names_pass_the_async_check_and_the_fictional_phone_block() -> None:
    await _pii().async_check(
        RunInput(input_content="seed admin@interpipe.example, 5550123456@x.example, 212-555-0142")
    )


def test_a_reserved_lookalike_domain_is_still_refused() -> None:
    error = _refusal("write to jane@example.com.evil.io")
    assert error.additional_data["detected_pii"] == ["email"]


def test_a_real_address_is_refused_with_its_kind_place_and_code_never_its_value() -> None:
    error = _refusal(f"hi\nmail\n  {REAL} today")

    assert error.error_id == "pii_detected"
    assert error.type == "input_check_error"
    assert str(error).startswith("Potential PII detected in input: an email address on line 3,")
    assert "columns 3–24" in str(error)
    assert error.additional_data["findings"] == [
        {"kind": "email", "where": "message", "start": 10, "end": 32, "line": 3, "column": 3}
    ]
    assert REAL not in str(error)
    assert REAL not in repr(error.additional_data)


def test_positions_count_in_the_persons_text_and_added_text_has_none() -> None:
    person = f"line one\nreach {REAL}"
    content = (
        f"[GUARDRAIL WARNING] PII detected: email: {REAL}\n"
        "<system-context>Current datetime: now</system-context>\n"
        f"{person}\n<hook-context>card 4111 1111 1111 1111</hook-context>"
    )

    error = _refusal(content, person)

    findings = error.additional_data["findings"]
    assert findings == [
        {"kind": "email", "where": "message", "start": 15, "end": 37, "line": 2, "column": 7},
        {
            "kind": "credit_card",
            "where": "context",
            "start": None,
            "end": None,
            "line": None,
            "column": None,
        },
    ], "the warning's echo of the address is not a second finding"
    assert "a credit card number in text added to the message" in str(error)
    assert "4111" not in str(error)


def test_more_than_five_findings_are_counted_not_listed() -> None:
    content = " ".join(f"p{i}@acme{i}.io" for i in range(7))
    error = _refusal(content)
    assert str(error).count("an email address") == 5
    assert "and 2 more" in str(error)


def test_masking_stars_real_values_and_keeps_reserved_ones() -> None:
    hook = _pii()
    hook.mask_pii = True
    run_input = RunInput(input_content=f"{REAL} and qa@example.com")
    hook.check(run_input)
    assert run_input.input_content == f"{'*' * len(REAL)} and qa@example.com"


def test_the_run_error_carries_the_code_and_the_findings() -> None:
    error = _refusal(f"to {REAL}")
    event = RunErrorEvent(
        content=str(error),
        error_type=error.type,
        error_id=error.error_id,
        additional_data=error.additional_data,
    )

    built = RunErrorHandler(None, None).build(event)

    assert isinstance(built, msg.RunError)
    assert built.code == "pii_detected"
    assert [f.model_dump() for f in built.findings] == error.additional_data["findings"]
    wire = built.model_dump(mode="json")
    assert wire["code"] == "pii_detected" and wire["findings"][0]["kind"] == "email"
    assert REAL not in built.model_dump_json()


def test_a_provider_failure_has_no_code() -> None:
    built = RunErrorHandler(None, None).build(
        RunErrorEvent(content="upstream 502", error_type="model_provider_error", error_id="x")
    )
    assert isinstance(built, msg.RunError)
    assert (built.code, built.findings) == ("", [])


def test_igni_own_warning_check_lets_reserved_names_pass() -> None:
    assert PIIGuardrail().check("admin@interpipe.example 212-555-0123").passed
    assert not PIIGuardrail().check(REAL).passed


# ── Over a real backend: the refusal reaches the client, never the model ──


@pytest.fixture
def brain(monkeypatch) -> Brain:
    brain = Brain()
    monkeypatch.setattr(ModelRegistry, "get_model", lambda self, name=None: ScriptedModel(brain))
    monkeypatch.setattr(ModelRegistry, "get_context_window", lambda self, name=None: 200_000)
    return brain


@pytest.fixture
async def rig(tmp_path: Path, brain: Brain):
    rig = await Rig(tmp_path).start()
    try:
        yield rig
    finally:
        await rig.settle()
        await rig.stop()


async def test_a_refused_message_reaches_the_client_with_its_code_and_never_the_model(
    rig: Rig, brain: Brain
) -> None:
    text = f"Seed account:\n  login {REAL}"
    await asyncio.wait_for(rig.send(msg.UserMessage(id="m-1", text=text)), 30)

    (error,) = [m for m in rig.windows.sent if isinstance(m, msg.RunError)]
    assert error.code == "pii_detected"
    assert [f.model_dump() for f in error.findings] == [
        {"kind": "email", "where": "message", "start": 22, "end": 44, "line": 2, "column": 9}
    ]
    assert REAL not in error.error
    assert brain.calls == 0, "no model call for a refused message"

    await asyncio.wait_for(rig.send(msg.UserMessage(id="m-2", text="hello again")), 30)
    await rig.settle()

    assert brain.shown, "the next message reached the model"
    for shown in brain.shown:
        assert not shown.has("Potential PII"), shown.lines
        assert not shown.has(REAL), shown.lines


async def test_a_reserved_test_account_reaches_the_model_unchanged(rig: Rig, brain: Brain) -> None:
    text = "Seed account: admin@interpipe.example / Passw0rd!"
    await asyncio.wait_for(rig.send(msg.UserMessage(id="m-1", text=text)), 30)
    await rig.settle()

    assert not [m for m in rig.windows.sent if isinstance(m, msg.RunError)]
    (shown,) = brain.shown
    assert shown.has(text)
    assert not shown.has("GUARDRAIL WARNING")
