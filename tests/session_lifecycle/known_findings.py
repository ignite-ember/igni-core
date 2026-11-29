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
        Finding.of("F11", "/fork during a turn leaves that turn out of the fork", "history"),
        Finding.of(
            "F12",
            "after a restart the interrupted-run note repeats a turn the model already sees",
            "history",
            racy=True,
        ),
        Finding.of("F15", "nothing ends a turn whose model keeps calling tools", "bounded-run"),
    ]
}

# cell id (``state.action``, or a scenario's id) -> the findings that turn it red.
# The findings that main has fixed are gone from this map: F01, F02, F03, F09 and F10
# by #74 and #76, F04 and F05 by #86, F06 by #86, F13 and F17 by #85, the main
# agent's part of F07 and igni's credentials in F14 by #63 and #65, and F14 itself
# by #77 — Bypass keeps every secret file from a read, and F07, F08 and F16
# by the token accounting — a run's usage is counted once, and a run that
# never ended keeps what the calls that finished used.
#
# A cell whose findings are all races (or masked by one) is a non-strict xfail: Linux CI
# and macOS land the same save at different moments. Every other cell is strict.
CELLS: dict[str, tuple[str, ...]] = {
    "cancelled.fork": ("F11",),
    "continuing.fork": ("F11",),
    "errored.fork": ("F11",),
    "paused.restart": ("F12",),
    "runaway.unattended": ("F15",),
    "tool.fork": ("F11",),
}
