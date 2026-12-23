"""What igni hands the process that sets an eval suite's work folder up as a cloud VM's unprivileged user."""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, Field


class EvalFixture(BaseModel):
    """One fixture: ``source`` under the fixtures folder, copied to ``target`` under the work folder."""

    source: str
    target: str


class EvalSetupSpec(BaseModel):
    """The suite's fixtures and setup hook, and the folders they work in."""

    work_dir: Path
    project_dir: Path
    fixtures_root: Path
    fixtures: list[EvalFixture] = Field(default_factory=list)
    setup_module: str | None = None


class EvalSetupAnswer(BaseModel):
    """How the setup went: nothing, or the error it raised."""

    error: str | None = None
    error_type: str | None = None
