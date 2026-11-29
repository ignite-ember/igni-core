"""Schedule tools — lets the AI agent create, list, and cancel scheduled tasks."""

from datetime import datetime

from agno.tools import Toolkit

from igni_core.core.scheduler.models import ScheduledTask
from igni_core.core.scheduler.parser import parse_time
from igni_core.core.scheduler.person_zone import PersonTimeZone
from igni_core.core.scheduler.recurrence import Recurrence
from igni_core.core.scheduler.store import TaskStore


class ScheduleTools(Toolkit):
    """Toolkit for managing scheduled tasks from within agent conversations."""

    def __init__(self, store: TaskStore | None = None, project_dir: str | None = None, **kwargs):
        super().__init__(name="schedule_tools", **kwargs)
        # Lazy: ``TaskStore()`` runs alembic migrations against the
        # per-project state.db on construction. Defer that until the
        # first tool call so cheap toolkit-creation paths (mocks, agent
        # registration) don't open a database.
        self._store: TaskStore | None = store
        # Without this the store falls back to Path.cwd(), which is the
        # BE process cwd — not the session's project — in ws mode.
        self._project_dir = project_dir
        self.register(self.schedule_task)
        self.register(self.list_scheduled_tasks)
        self.register(self.cancel_scheduled_task)

    def _ensure_store(self) -> TaskStore:
        if self._store is None:
            self._store = TaskStore(project_dir=self._project_dir)
        return self._store

    async def schedule_task(self, description: str, when: str) -> str:
        """Schedule a task for deferred or recurring execution.

        Args:
            description: What the task should do (e.g., "Review the codebase for security issues").
            when: When to run it. Supports:
                  One-shot: "in 5 minutes", "at 5pm", "tomorrow", "2026-03-20 14:00"
                  Recurring: "every 30 minutes", "daily", "daily at 9am",
                             "hourly", "weekly", "every 2 hours"

        Returns:
            Confirmation message with the task ID and scheduled time.
        """
        # Read in the person's zone. Never a run mode: the agent's tasks
        # start in Ask, and only the person loosens one (set_scheduled_task_mode).
        zone = PersonTimeZone.shared().current()
        # Try recurring first
        result = Recurrence.parse(when, zone.now())
        if result is not None:
            canonical = result.recurrence.canonical()
            first_scheduled = result.first_scheduled
            task = ScheduledTask.new(
                description=description,
                scheduled_at=first_scheduled,
                recurrence=canonical,
                time_zone=zone.name,
            )
            await self._ensure_store().add(task)
            return (
                f'Scheduled recurring task `{task.id}`: "{description}" '
                f"({canonical}, first run at {first_scheduled.strftime('%Y-%m-%d %H:%M')})."
            )

        # One-shot
        scheduled_at_parsed = parse_time(when, zone.now())
        if scheduled_at_parsed is None:
            return (
                f"Could not parse time: '{when}'. Try:\n"
                "  One-shot: 'in 30 minutes', 'at 5pm', 'tomorrow'\n"
                "  Recurring: 'daily', 'every 2 hours', 'weekly at 9am'"
            )
        scheduled_at: datetime = scheduled_at_parsed

        task = ScheduledTask.new(
            description=description,
            scheduled_at=scheduled_at,
            time_zone=zone.name,
        )
        await self._ensure_store().add(task)
        return f'Scheduled task `{task.id}`: "{description}" at {scheduled_at.strftime("%Y-%m-%d %H:%M")}.'

    async def list_scheduled_tasks(self, include_done: bool = False) -> str:
        """List scheduled tasks.

        Args:
            include_done: If True, include completed/failed/cancelled tasks.

        Returns:
            Formatted list of tasks.
        """
        tasks = await self._ensure_store().get_all(include_done=include_done)
        if not tasks:
            return "No scheduled tasks."

        lines = []
        for t in tasks:
            time_str = t.scheduled_at.strftime("%Y-%m-%d %H:%M")
            recur = f" ({t.recurrence})" if t.recurrence else ""
            lines.append(f"- [{t.id}] {t.status.value} | {time_str}{recur} | {t.description}")
        return "\n".join(lines)

    async def cancel_scheduled_task(self, task_id: str) -> str:
        """Cancel a scheduled task (stops recurring tasks too).

        Args:
            task_id: The task ID to cancel.

        Returns:
            Confirmation or error message.
        """
        task = await self._ensure_store().get(task_id)
        if not task:
            return f"Task not found: {task_id}"
        if not task.status.is_active:
            return f"Task {task_id} is already {task.status.value}."
        await self._ensure_store().cancel(task_id)
        recur_note = " (recurring schedule stopped)" if task.recurrence else ""
        return f'Cancelled task {task_id}: "{task.description}"{recur_note}.'
