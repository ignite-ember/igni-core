"""Agno's PII guardrail, refusing with what it found and where."""

from __future__ import annotations

from agno.exceptions import CheckTrigger, InputCheckError
from agno.guardrails.pii import PIIDetectionGuardrail
from agno.run.agent import RunInput
from agno.run.team import TeamRunInput

from igni_core.core.guardrails.person_message import PersonMessage
from igni_core.core.guardrails.pii_scan import PIIScan


class PIIRefusalGuardrail(PIIDetectionGuardrail):
    """Agno's patterns, reserved example names allowed, each finding's kind and place reported.

    Agno's own refusal said only "Potential PII detected in input". The
    refusal goes to the person and the client, never to the model: the
    pre-hook raises before any model call.
    """

    def check(self, run_input: RunInput | TeamRunInput) -> None:
        self._refuse_or_mask(run_input)

    async def async_check(self, run_input: RunInput | TeamRunInput) -> None:
        self._refuse_or_mask(run_input)

    def _refuse_or_mask(self, run_input: RunInput | TeamRunInput) -> None:
        content = run_input.input_content_string()
        scan = PIIScan(content, PersonMessage.current())
        findings = scan.findings(self.pii_patterns)
        if not findings:
            return
        if self.mask_pii:
            run_input.input_content = PIIScan(content).masked(self.pii_patterns)
            return
        raise InputCheckError(
            PIIScan.describe(findings),
            additional_data={
                "detected_pii": sorted({finding.kind for finding in findings}),
                "findings": [finding.model_dump() for finding in findings],
            },
            check_trigger=CheckTrigger.PII_DETECTED,
        )
