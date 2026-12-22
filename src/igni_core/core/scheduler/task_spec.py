"""What a program asks for when it makes or changes a scheduled task."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from igni_core.core.scheduler.cron import CronSchedule
from igni_core.core.scheduler.models import ScheduledTask
from igni_core.core.scheduler.parser import parse_time
from igni_core.core.scheduler.recurrence import Recurrence
from igni_core.core.scheduler.run_mode import TaskRunMode
from igni_core.core.scheduler.task_zone import TaskTimeZone
from igni_core.core.shell_secrets.schemas import MAX_DECLARED_SECRETS, SecretName

#: Why a program cannot set Auto.
AUTO_REFUSAL = (
    "Auto (`bypassPermissions`) runs without asking, which only the person sets, in igni's "
    "window (`set_scheduled_task_mode`)"
)


class ScheduledTaskSpec(BaseModel):
    """A task to make: what it runs, when, how often, and how a failed run is tried again."""

    model_config = ConfigDict(extra="ignore")

    description: str = Field(
        min_length=1,
        description="The prompt the agent runs; for a workflow task, the name it is listed under.",
    )
    when: str = Field(
        default="",
        description="When it runs, as the `/schedule` command reads it: `in 30 minutes`, `at 5pm`, "
        "`2026-03-20 14:00`, or a repeat such as `every 2 hours`, `daily at 9am`, `weekly`. "
        "Leave empty when `cron` is given.",
    )
    cron: str = Field(
        default="",
        description="A five-field cron expression (`minute hour day month weekday`, e.g. "
        "`0 9 * * 1-5`), read in `time_zone`. Takes the place of `when`.",
    )
    time_zone: str = Field(
        default="",
        description="The IANA zone the times are read in; empty for the person's (`set_time_zone`).",
    )
    workflow: str = Field(
        default="", description="A workflow to start instead of a prompt, by name; empty for none."
    )
    workflow_args: dict[str, JsonValue] = Field(
        default_factory=dict, description="The input the workflow is started with."
    )
    retries: int = Field(
        default=0,
        ge=0,
        le=ScheduledTask.MAX_RETRIES,
        description="How many times a failed run is tried again, a minute apart; at most 5.",
    )
    secrets: list[SecretName] | None = Field(
        default=None,
        max_length=MAX_DECLARED_SECRETS,
        description="The only named secrets the task's runs' shell commands get, by name; omit "
        "or null for every secret the VM holds, `[]` for none. A name the VM does not hold "
        "fails the run.",
    )
    permission_mode: TaskRunMode = Field(
        default=TaskRunMode.ASK,
        description="`default` (Ask: pause and ask) or `dontAsk` (Strict: refuse what is not "
        "allowed). Auto is the person's to set, in igni's window.",
    )

    def to_task(self, zone: TaskTimeZone) -> ScheduledTask:
        """The task this asks for, its times read in its own zone or ``zone``; ``ValueError`` if none."""
        if self.permission_mode is TaskRunMode.AUTO:
            raise ValueError(AUTO_REFUSAL)
        if self.time_zone:
            zone = TaskTimeZone.named(self.time_zone)
        first, recurrence = self._timing(zone)
        return ScheduledTask.new(
            description=self.description,
            scheduled_at=first,
            recurrence=recurrence,
            time_zone=zone.name,
            permission_mode=self.permission_mode,
            workflow=self.workflow,
            workflow_args=self.workflow_args,
            retries=self.retries,
            secrets=self.secrets,
        )

    def _timing(self, zone: TaskTimeZone) -> tuple[datetime, str]:
        """Its first wall-clock time and its canonical recurrence."""
        if self.cron and self.when:
            raise ValueError("give either `when` or `cron`, not both")
        now = zone.now()
        if self.cron:
            schedule = CronSchedule.parse(self.cron)
            first = schedule.next_wall_after(now) if schedule is not None else None
            if schedule is None or first is None:
                raise ValueError(f"`cron` is not a five-field cron expression: {self.cron!r}")
            return first, schedule.canonical()
        if not self.when:
            raise ValueError("say when the task runs: `when` or `cron`")
        repeat = Recurrence.parse(self.when, now)
        if repeat is not None:
            return repeat.first_scheduled, repeat.recurrence.canonical()
        once = parse_time(self.when, now)
        if once is None:
            raise ValueError(f"could not read `when`: {self.when!r}")
        return once, ""


__all__ = ["AUTO_REFUSAL", "ScheduledTaskSpec"]
