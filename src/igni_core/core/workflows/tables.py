"""The tables of the durable workflow runs, in the project's database.

``workflow_runs`` holds one row per run, ``workflow_steps`` one per
``agent()``, ``tool()`` or other step of it, and ``workflow_waits`` what a
run waits for: a person's answer or a time. Instants are Unix milliseconds.
"""

from __future__ import annotations

from sqlalchemy import BigInteger, Index, Integer, PrimaryKeyConstraint, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from igni_core.core.db.base import Base
from igni_core.core.db.scope import ScopedColumns


class WorkflowRunModel(ScopedColumns, Base):
    __tablename__ = "workflow_runs"
    __table_args__ = (
        PrimaryKeyConstraint(
            "org", "producer", "project", "workflow_run_id", name="pk_workflow_runs"
        ),
        Index("ix_workflow_runs_state", "org", "producer", "project", "state"),
        Index("ix_workflow_runs_session", "org", "producer", "project", "session_id"),
    )

    workflow_run_id: Mapped[str] = mapped_column(String, nullable=False)
    session_id: Mapped[str] = mapped_column(String, nullable=False)
    name: Mapped[str] = mapped_column(String, nullable=False)
    script: Mapped[str] = mapped_column(Text, nullable=False)
    script_hash: Mapped[str] = mapped_column(String, nullable=False)
    format_version: Mapped[int] = mapped_column(Integer, nullable=False)
    #: The run's input, as JSON.
    args: Mapped[str] = mapped_column(Text, nullable=False, server_default="{}")
    state: Mapped[str] = mapped_column(String, nullable=False)
    detail: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    failed_step: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    #: The run's own approvals policy; null to run in the session's mode.
    approvals: Mapped[str | None] = mapped_column(String, nullable=True)
    #: Names of secrets as a JSON list, never a value; null for all.
    secrets: Mapped[str | None] = mapped_column(Text, nullable=True)
    retry_of: Mapped[str] = mapped_column(String, nullable=False, server_default="")
    claim: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    owner: Mapped[str] = mapped_column(String, nullable=False, server_default="")
    heartbeat: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="0")
    started_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    ended_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class WorkflowStepModel(ScopedColumns, Base):
    __tablename__ = "workflow_steps"
    __table_args__ = (
        PrimaryKeyConstraint(
            "org", "producer", "project", "workflow_run_id", "name", name="pk_workflow_steps"
        ),
    )

    workflow_run_id: Mapped[str] = mapped_column(String, nullable=False)
    name: Mapped[str] = mapped_column(String, nullable=False)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    #: SHA-256 of the step's kind and input: a replay that asks for something else is stopped.
    fingerprint: Mapped[str] = mapped_column(String, nullable=False)
    label: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    on_interrupted: Mapped[str] = mapped_column(String, nullable=False, server_default="ask")
    state: Mapped[str] = mapped_column(String, nullable=False)
    #: The whole result, as JSON.
    result: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    finish_order: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    started_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    finished_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class WorkflowWaitModel(ScopedColumns, Base):
    __tablename__ = "workflow_waits"
    __table_args__ = (
        PrimaryKeyConstraint(
            "org", "producer", "project", "workflow_run_id", "name", name="pk_workflow_waits"
        ),
        Index("ix_workflow_waits_due", "org", "producer", "project", "state", "due_at"),
    )

    workflow_run_id: Mapped[str] = mapped_column(String, nullable=False)
    #: The step that waits.
    name: Mapped[str] = mapped_column(String, nullable=False)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    #: What it waits for, as JSON: the question asked, or the conditions.
    request: Mapped[str] = mapped_column(Text, nullable=False)
    state: Mapped[str] = mapped_column(String, nullable=False)
    opened_at: Mapped[int] = mapped_column(BigInteger, nullable=False)
    #: When igni next has something to do about it: a reminder, a time waited for, the expiry.
    due_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    expires_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    remind_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    resolved_at: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    #: What the script receives, as JSON.
    answer: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: Who answered, and through what.
    answered_by: Mapped[str] = mapped_column(String, nullable=False, server_default="")
    via: Mapped[str] = mapped_column(String, nullable=False, server_default="")


__all__ = ["WorkflowRunModel", "WorkflowStepModel", "WorkflowWaitModel"]
