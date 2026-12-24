"""Scheduler data models.

Domain types for the deferred-task queue: :class:`TaskStatus` (the
task lifecycle) and :class:`ScheduledTask` (one queued task).

These types are view-free. The chat renderings live in
:mod:`igni_core.backend.schemas_scheduler`, and a frontend that wants
a status glyph maps from the enum on its own side — the same split
the sibling ``schemas_loop.py`` views make.
"""

import uuid
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import ClassVar

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from igni_core.core.scheduler.cron import CronSchedule
from igni_core.core.scheduler.recurrence import Recurrence
from igni_core.core.scheduler.run_mode import TaskRunMode
from igni_core.core.scheduler.task_zone import TaskTimeZone
from igni_core.core.shell_secrets.schemas import MAX_DECLARED_SECRETS, SecretName


class TaskStatus(str, Enum):
    """Lifecycle of one scheduled task.

    ``pending`` (waiting for its time), ``running`` (executing now),
    ``completed`` (finished successfully), ``failed`` (finished with an
    error) or ``cancelled`` (cancelled before it ran).
    """

    pending = "pending"
    running = "running"
    completed = "completed"
    failed = "failed"
    cancelled = "cancelled"

    @property
    def is_active(self) -> bool:
        """Domain fact: ``pending`` and ``running`` are the not-done states.

        Kept as a pure enum concern (no view coupling) so dispatch
        sites ask ``task.status.is_active`` rather than repeating the
        pair of literals.
        """
        return self in (TaskStatus.pending, TaskStatus.running)


# ``recurrence`` accepts only the canonical ``every N <unit>`` or
# ``cron <five fields>`` form (the field validator below enforces it). User-facing phrases ("daily",
# "weekly") must go through Recurrence.parse and be stored as
# ``.canonical()``. After completion, the runner creates the next
# occurrence automatically.
class ScheduledTask(BaseModel):
    """A prompt or a workflow scheduled to run at a later time, once or repeatedly.

    When a recurring task completes, igni schedules its next occurrence
    as a new task; a failed run is tried again as one more, while it has
    retries left.
    """

    #: The most retries a task may ask for.
    MAX_RETRIES: ClassVar[int] = 5

    id: str = Field(description="Short identifier of the task (8 hex characters).")
    description: str = Field(
        description="What the task does: the prompt igni runs when it is due, or the name a "
        "workflow task is listed under."
    )
    scheduled_at: datetime = Field(
        description="When the task is due to run, as a wall-clock time in its `time_zone`."
    )
    created_at: datetime = Field(
        default_factory=datetime.now,
        description="When the task was scheduled, in the machine's local time.",
    )
    status: TaskStatus = Field(
        default=TaskStatus.pending, description="Where the task is in its lifecycle."
    )
    result: str = Field(
        default="", description="Output of the run once it completed. Empty until then."
    )
    error: str = Field(
        default="", description="Error message when the run failed. Empty otherwise."
    )
    recurrence: str = Field(
        default="",
        description="Repeat pattern: `every N <minutes|hours|days|weeks>` (e.g. `every 1 days`), "
        "or `cron <minute> <hour> <day> <month> <weekday>` read in `time_zone` (e.g. "
        "`cron 0 9 * * 1-5`). Empty for a one-time task.",
    )
    workflow: str = Field(
        default="",
        description="The workflow the task starts instead of a prompt, by name; empty for a prompt.",
    )
    workflow_args: dict[str, JsonValue] = Field(
        default_factory=dict, description="The input the workflow is started with."
    )
    retries: int = Field(
        default=0,
        ge=0,
        le=5,
        description="How many times a failed run is tried again, a minute apart; at most 5.",
    )
    secrets: list[SecretName] | None = Field(
        default=None,
        max_length=MAX_DECLARED_SECRETS,
        description="The only named secrets the task's runs' shell commands get; null for all "
        "the VM holds, `[]` for none.",
    )
    attempt: int = Field(
        default=0, ge=0, description="0 for the task's own run; 1 and on for its retries."
    )
    retry_of: str = Field(
        default="", description="The `run_id` of the failed run this occurrence tries again."
    )
    series_id: str = Field(
        default="",
        description="The id of the task's first occurrence: every occurrence of a recurring "
        "task shares it, and its runs are listed under it. A one-time task's own `id`.",
    )
    permission_mode: TaskRunMode = Field(
        default=TaskRunMode.ASK,
        description="How the task's runs treat approvals: `default` (Ask: pause and ask), "
        "`bypassPermissions` (Auto: run without asking), `dontAsk` (Strict: refuse what is "
        "not allowed).",
    )
    time_zone: str = Field(
        default="",
        validate_default=True,
        description=(
            "The IANA time zone `scheduled_at` is read in, e.g. `Europe/Amsterdam`; "
            "empty means the machine's own zone."
        ),
    )

    @field_validator("time_zone")
    @classmethod
    def _readable_zone(cls, value: str) -> str:
        """An unknown or empty zone is read as the machine's."""
        return TaskTimeZone.named(value).name

    due_at: datetime | None = Field(
        default=None,
        description="When the task is due, as a UTC instant: `scheduled_at` read in `time_zone`.",
    )

    @model_validator(mode="after")
    def _own_series_and_instant(self) -> "ScheduledTask":
        """A task that starts a series is that series; its instant follows from its wall time."""
        if not self.series_id:
            self.series_id = self.id
        if self.due_at is None:
            self.due_at = self.zone.to_utc(self.scheduled_at)
        elif self.due_at.tzinfo is None:
            self.due_at = self.due_at.replace(tzinfo=UTC)
        return self

    @property
    def due(self) -> datetime:
        """``due_at``, which validation always fills."""
        assert self.due_at is not None
        return self.due_at

    @property
    def zone(self) -> TaskTimeZone:
        """The zone the task's times are read in."""
        return TaskTimeZone.named(self.time_zone)

    def next_occurrence(self, now: datetime) -> "ScheduledTask | None":
        """The task's next occurrence after ``now`` (UTC), or ``None`` for a one-time task."""
        recurrence = self.recurrence_obj
        if recurrence is None:
            return None
        due = recurrence.next_in(self.zone, self.scheduled_at, self.due, now=now)
        return ScheduledTask.new(
            description=self.description,
            scheduled_at=self.zone.to_wall(due),
            recurrence=self.recurrence,
            time_zone=self.time_zone,
            permission_mode=self.permission_mode,
            series_id=self.series_id,
            due_at=due,
            workflow=self.workflow,
            workflow_args=self.workflow_args,
            retries=self.retries,
            secrets=self.secrets,
        )

    #: How long a failed run waits before it is tried again.
    RETRY_AFTER: ClassVar[timedelta] = timedelta(minutes=1)

    def retry(self, failed_run_id: str, now: datetime) -> "ScheduledTask | None":
        """One more try of this occurrence after ``failed_run_id``, or ``None`` with none left."""
        if self.attempt >= self.retries:
            return None
        due = now.astimezone(UTC) + self.RETRY_AFTER
        return ScheduledTask.new(
            description=self.description,
            scheduled_at=self.zone.to_wall(due),
            time_zone=self.time_zone,
            permission_mode=self.permission_mode,
            series_id=self.series_id,
            due_at=due,
            workflow=self.workflow,
            workflow_args=self.workflow_args,
            retries=self.retries,
            secrets=self.secrets,
            attempt=self.attempt + 1,
            retry_of=failed_run_id,
        )

    def once_more(self, now: datetime) -> "ScheduledTask":
        """This task due at ``now``, once, in the same series: its own schedule stays as it is."""
        due = now.astimezone(UTC)
        return ScheduledTask.new(
            description=self.description,
            scheduled_at=self.zone.to_wall(due),
            time_zone=self.time_zone,
            permission_mode=self.permission_mode,
            series_id=self.series_id,
            due_at=due,
            workflow=self.workflow,
            workflow_args=self.workflow_args,
            retries=self.retries,
            secrets=self.secrets,
        )

    @classmethod
    def new(
        cls,
        description: str,
        scheduled_at: datetime,
        recurrence: str = "",
        *,
        time_zone: str = "",
        permission_mode: TaskRunMode = TaskRunMode.ASK,
        series_id: str = "",
        due_at: datetime | None = None,
        workflow: str = "",
        workflow_args: dict[str, JsonValue] | None = None,
        retries: int = 0,
        secrets: list[str] | None = None,
        attempt: int = 0,
        retry_of: str = "",
    ) -> "ScheduledTask":
        """Construct a fresh task with a generated 8-hex-char id.

        Owns the id-generation invariant so callers stop duplicating
        ``uuid.uuid4().hex[:8]`` across the four call sites that
        schedule a task — the backend ``/schedule`` coordinator, the
        two paths of the agent-facing
        :class:`~igni_core.core.tools.schedule.ScheduleTools` toolkit,
        and the recurring-task rescheduler in
        :class:`~igni_core.core.scheduler.runner.SchedulerRunner`.
        Same "behaviour on the model" pattern as the
        :meth:`TaskStatus.is_active` property above.
        """
        return cls(
            id=uuid.uuid4().hex[:8],
            description=description,
            scheduled_at=scheduled_at,
            recurrence=recurrence,
            time_zone=TaskTimeZone.named(time_zone).name,
            permission_mode=permission_mode,
            series_id=series_id,
            due_at=due_at,
            workflow=workflow,
            workflow_args=workflow_args or {},
            retries=retries,
            secrets=secrets,
            attempt=attempt,
            retry_of=retry_of,
        )

    @field_validator("recurrence")
    @classmethod
    def _recurrence_must_be_canonical(cls, v: str) -> str:
        """Fail loudly if the recurrence string isn't the canonical form.

        The DB column stores a plain string for wire-compatibility, but
        every non-empty value must round-trip through
        :meth:`Recurrence.from_canonical` — otherwise ``recurrence_obj``
        would silently return ``None`` and the rescheduler would drop
        the recurring task without an error at construction time.
        """
        if v and Recurrence.from_canonical(v) is None:
            cron = CronSchedule.parse(v) if v.startswith("cron ") else None
            if cron is None or cron.canonical() != v:
                raise ValueError(
                    f"recurrence must be canonical (e.g. 'every 1 days' or 'cron 0 9 * * 1-5'), "
                    f"got {v!r}"
                )
        return v

    @property
    def recurrence_obj(self) -> Recurrence | CronSchedule | None:
        """Typed view of the persisted recurrence string.

        Returns ``None`` for one-shot tasks (``recurrence == ""``) so
        callers can guard with a single ``if task.recurrence_obj``
        check instead of re-parsing the canonical string at every use
        site. Replaces the old ``next_occurrence_from_recurrence``
        free-function — the operation now lives on the value object.
        """
        if self.recurrence.startswith("cron "):
            return CronSchedule.parse(self.recurrence)
        return Recurrence.from_canonical(self.recurrence)
