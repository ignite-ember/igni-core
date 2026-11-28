"""The findings the matrix exposes today, and which cells each one turns red."""

from __future__ import annotations

from pydantic import BaseModel, Field

from tests.session_lifecycle.schemas.finding import Finding


class KnownFindings(BaseModel):
    """The cells a set of findings explains, and the invariants they may break there."""

    finding_ids: list[str] = Field(default_factory=list)
    invariants: frozenset[str] = Field(default_factory=frozenset)
    strict: bool = Field(default=True, description="Whether the cell fails on every run.")

    def describe(self) -> str:
        names = ", ".join(f"{f} ({FINDINGS[f].title})" for f in self.finding_ids)
        return f"known finding(s) {names}"

    @classmethod
    def for_cell(cls, cell: str) -> KnownFindings | None:
        ids = CELLS.get(cell)
        if not ids:
            return None
        invariants: frozenset[str] = frozenset()
        for finding_id in ids:
            invariants |= FINDINGS[finding_id].invariants
        found = [FINDINGS[f] for f in ids]
        masked = {m for f in found if f.racy for m in f.masks}
        # Strict unless everything here is a race, or masked by one: then a run can pass.
        strict = any(not f.racy and f.finding_id not in masked for f in found)
        return cls(finding_ids=list(ids), invariants=invariants, strict=strict)


FINDINGS: dict[str, Finding] = {
    f.finding_id: f
    for f in [
        Finding.of(
            "F07",
            "a sub-agent run that paused is counted again in the session's tokens",
            "tokens-once",
        ),
        Finding.of(
            "F08",
            "the session's token total loses a run that ran beside another save",
            "tokens-lost",
            racy=True,
            masks=("F07",),
        ),
        Finding.of("F11", "/fork during a turn leaves that turn out of the fork", "history"),
        Finding.of(
            "F12",
            "after a restart the interrupted-run note repeats a turn the model already sees",
            "history",
            racy=True,
        ),
        Finding.of("F14", "Bypass shows the model the project's .env", "no-secret"),
        Finding.of("F15", "nothing ends a turn whose model keeps calling tools", "bounded-run"),
        Finding.of(
            "F16",
            "a cancelled run's model call is counted in the session's tokens, or not, by timing",
            "tokens-lost",
            "tokens-once",
            racy=True,
        ),
    ]
}

# cell id (``state.action``, or a scenario's id) -> the findings that turn it red.
# The findings that main has fixed are gone from this map: F01, F02, F03, F09 and F10
# by #74 and #76, F04 and F05 by #86, F06 by #86, F13 and F17 by #85, and the main
# agent's part of F07 and igni's credentials in F14 by #63 and #65.
#
# A cell whose findings are all races (or masked by one) is a non-strict xfail: Linux CI
# and macOS land the same save at different moments. Every other cell is strict.
CELLS: dict[str, tuple[str, ...]] = {
    "cancelled.approve": ("F16",),
    "cancelled.cancel": ("F16",),
    "cancelled.cancel_twice": ("F16",),
    "cancelled.deny": ("F16",),
    "cancelled.deny_feedback": ("F16",),
    "cancelled.follow_up": ("F16",),
    "cancelled.fork": ("F11",),
    "cancelled.reconnect": ("F16",),
    "cancelled.reload": ("F16",),
    "cancelled.restart": ("F16",),
    "cancelled.second_window": ("F16",),
    "cancelled.switch_model": ("F16",),
    "cancelled.two_follow_ups": ("F16",),
    "continuing.fork": ("F11",),
    "continuing.restart": ("F08",),
    "errored.fork": ("F11",),
    "paused.cancel": ("F16",),
    "paused.cancel_twice": ("F16",),
    "paused.follow_up": ("F16",),
    "paused.restart": ("F12",),
    "paused.two_follow_ups": ("F16",),
    "runaway.unattended": ("F15",),
    "secret.bypass.dotenv": ("F14",),
    "subagent.cancel": ("F16",),
    "subagent.cancel_twice": ("F16",),
    "subagent.approve": ("F07",),
    "subagent.deny": ("F07",),
    "subagent.deny_feedback": ("F07",),
    "subagent.follow_up": ("F07",),
    "subagent.reconnect": ("F07",),
    "subagent.reload": ("F07",),
    "subagent.restart": ("F08",),
    "subagent.second_window": ("F07",),
    "subagent.switch_model": ("F07",),
    "subagent.two_follow_ups": ("F07",),
    "tool.fork": ("F11",),
}
