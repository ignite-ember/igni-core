"""Where the PII patterns match in a message, and how to tell the person without the value."""

from __future__ import annotations

import re
from collections.abc import Mapping

from igni_core.core.guardrails.reserved_names import ReservedNames
from igni_core.protocol.schemas import PIIFinding


class PIIScan:
    """The PII a message carries, by kind and place, reserved example names left out.

    ``content`` is what the guardrail checks: the message the model would get.
    ``person`` is the text the person sent (:class:`PersonMessage`); a match
    inside it is placed in it, a match elsewhere is ``context``. Without it,
    or when igni rewrote it past finding, ``content`` is taken as the message.
    """

    _KINDS: Mapping[str, str] = {
        "Email": "email",
        "Phone": "phone",
        "SSN": "ssn",
        "Credit Card": "credit_card",
    }
    _LABELS: Mapping[str, str] = {
        "email": "an email address",
        "phone": "a phone number",
        "ssn": "a social security number",
        "credit_card": "a credit card number",
    }
    _SHOWN = 5

    def __init__(self, content: str, person: str | None = None) -> None:
        self._content = content
        found = content.find(person) if person else -1
        self._person = person if found >= 0 else content
        self._offset = max(found, 0)

    def findings(self, patterns: Mapping[str, re.Pattern[str]]) -> list[PIIFinding]:
        """What ``patterns`` find, one per span, in order; an echo of a message finding is dropped."""
        placed = [
            (self._place(kind, *match.span()), match.group(0))
            for kind, match in self._kept(patterns)
        ]
        in_message = {value for finding, value in placed if finding.where == "message"}
        return [
            finding
            for finding, value in placed
            if finding.where == "message" or value not in in_message
        ]

    def masked(self, patterns: Mapping[str, re.Pattern[str]]) -> str:
        """``content`` with every match but a reserved name's starred out."""
        chars = list(self._content)
        for _, match in self._kept(patterns):
            chars[match.start() : match.end()] = "*" * (match.end() - match.start())
        return "".join(chars)

    def _kept(self, patterns: Mapping[str, re.Pattern[str]]) -> list[tuple[str, re.Match[str]]]:
        """Every match by kind, in order, one per span, none inside a reserved name."""
        matches = [
            (self._KINDS.get(name, name), match)
            for name, pattern in patterns.items()
            for match in pattern.finditer(self._content)
        ]
        reserved = [m.span() for kind, m in matches if self._reserved(kind, m.group(0))]
        seen: set[tuple[int, int]] = set()
        kept: list[tuple[str, re.Match[str]]] = []
        for kind, match in sorted(matches, key=lambda item: item[1].start()):
            span = match.span()
            if span in seen or any(s <= span[0] and span[1] <= e for s, e in reserved):
                continue
            seen.add(span)
            kept.append((kind, match))
        return kept

    @classmethod
    def describe(cls, findings: list[PIIFinding]) -> str:
        """The refusal the person reads: each finding's kind and place, never its value."""
        parts = [cls._phrase(finding) for finding in findings[: cls._SHOWN]]
        if len(findings) > cls._SHOWN:
            parts.append(f"and {len(findings) - cls._SHOWN} more")
        return (
            f"Potential PII detected in input: {'; '.join(parts)}. The message was not sent "
            "to the model. Remove it or replace it (an address at a reserved domain such as "
            "example.com passes), or ask whoever manages igni about guardrails.pii_detection."
        )

    @staticmethod
    def _reserved(kind: str, value: str) -> bool:
        if kind == "email":
            return ReservedNames.email(value)
        if kind == "phone":
            return ReservedNames.phone(value)
        return False

    def _place(self, kind: str, start: int, end: int) -> PIIFinding:
        start -= self._offset
        end -= self._offset
        if start < 0 or end > len(self._person):
            return PIIFinding(kind=kind, where="context")
        line_start = self._person.rfind("\n", 0, start) + 1
        return PIIFinding(
            kind=kind,
            where="message",
            start=start,
            end=end,
            line=self._person.count("\n", 0, start) + 1,
            column=start - line_start + 1,
        )

    @classmethod
    def _phrase(cls, finding: PIIFinding) -> str:
        label = cls._LABELS.get(finding.kind, f"a match for the {finding.kind!r} pattern")
        if finding.where == "context" or finding.column is None or finding.start is None:
            return f"{label} in text added to the message (an attached file or a hook's context)"
        assert finding.end is not None
        last = finding.column + finding.end - finding.start - 1
        return f"{label} on line {finding.line}, columns {finding.column}–{last}"
