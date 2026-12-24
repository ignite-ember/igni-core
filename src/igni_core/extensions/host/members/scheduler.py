"""``host.scheduler``: the scheduled tasks.

``run`` starts a stored task as the scheduler would. ``run_now`` runs its
prompt alone, in the calling session, so it finds the task first.
"""

from __future__ import annotations

from igni_core.core.scheduler.models import ScheduledTask
from igni_core.extensions.host.errors import HostModelError
from igni_core.extensions.host.members.base import Members
from igni_core.extensions.host.members.call import Call
from igni_core.extensions.host.members.reads import read_answer, read_answers
from igni_core.extensions.host.members.secret_names import secret_names
from igni_core.extensions.host.members.tag import call, get
from igni_core.extensions.host.rpc_wire.work import (
    CreateTaskArgs,
    ExecuteTaskArgs,
    ScheduledTaskArgs,
    ScheduledTasksArgs,
    UpdateTaskArgs,
)
from igni_core.extensions.host.spec import ErrorCode
from igni_core.protocol.rpc import RpcMethod


class SchedulerMembers(Members):
    @get("scheduler.tasks")
    async def tasks(self, c: Call) -> list[ScheduledTask]:
        return read_answers(ScheduledTask, await self._listing(c), method="scheduler.tasks")

    @call("scheduler.start")
    async def start(self, c: Call) -> None:
        await self.rpc(RpcMethod.START_SCHEDULER, c=c)

    @call("scheduler.run_now")
    async def run_now(self, c: Call) -> str:
        task_id = str(c.params["task_id"])
        task = next((t for t in await self._tasks(c) if t.id == task_id), None)
        if task is None:
            raise HostModelError(ErrorCode.NOT_FOUND, f"no scheduled task {task_id!r}")
        if task.workflow or task.secrets is not None:
            raise HostModelError(
                ErrorCode.INVALID,
                f"task {task_id} has a workflow or named secrets, which only its own run "
                "honours: start it with scheduler.run",
            )
        args = ExecuteTaskArgs(description=task.description)
        ran = await self.rpc(RpcMethod.EXECUTE_SCHEDULED_TASK, args, c=c)
        return str(ran["result"])

    @call("scheduler.run")
    async def run(self, c: Call) -> ScheduledTask:
        args = ScheduledTaskArgs(task_id=str(c.params["task_id"]))
        return read_answer(
            ScheduledTask,
            await self.rpc(RpcMethod.RUN_SCHEDULED_TASK, args, c=c),
            method="scheduler.run",
        )

    @call("scheduler.cancel")
    async def cancel(self, c: Call) -> None:
        args = ScheduledTaskArgs(task_id=c.params["task_id"])
        await self.rpc(RpcMethod.CANCEL_SCHEDULED_TASK, args, c=c)

    @call("scheduler.create")
    async def create(self, c: Call) -> ScheduledTask:
        args = CreateTaskArgs(**_task_fields(c.params))
        return read_answer(
            ScheduledTask,
            await self.rpc(RpcMethod.CREATE_SCHEDULED_TASK, args, c=c),
            method="scheduler.create",
        )

    @call("scheduler.update")
    async def update(self, c: Call) -> ScheduledTask:
        fields = _task_fields(c.params)
        fields["permission_mode"] = c.params.get("permission_mode")
        args = UpdateTaskArgs(task_id=str(c.params["task_id"]), **fields)
        return read_answer(
            ScheduledTask,
            await self.rpc(RpcMethod.UPDATE_SCHEDULED_TASK, args, c=c),
            method="scheduler.update",
        )

    @call("scheduler.delete")
    async def delete(self, c: Call) -> int:
        args = ScheduledTaskArgs(task_id=c.params["task_id"])
        deleted = await self.rpc(RpcMethod.DELETE_SCHEDULED_TASK, args, c=c)
        return int(deleted["removed"])

    @call("scheduler.secret_names")
    async def secret_names(self, c: Call) -> list[str]:
        found = await self.rpc(RpcMethod.LIST_SECRET_NAMES, c=c)
        return [str(name) for name in found["names"]]

    async def _tasks(self, c: Call) -> list[ScheduledTask]:
        """The scheduled tasks, read through the model that carries them."""
        return read_answers(ScheduledTask, await self._listing(c), method="scheduler.tasks")

    async def _listing(self, c: Call) -> list[dict]:
        """``get_scheduled_tasks``, done ones included, as the backend gives it."""
        found = await self.rpc(
            RpcMethod.GET_SCHEDULED_TASKS, ScheduledTasksArgs(include_done=True), c=c
        )
        if not isinstance(found, list):
            raise HostModelError(
                ErrorCode.FAILED,
                f"scheduler.tasks answered with {type(found).__name__}, not a list",
            )
        return found


def _task_fields(params: dict) -> dict:
    """The task a call describes, as the backend's arguments name it."""
    return {
        "description": str(params["description"]),
        "when": str(params.get("when") or ""),
        "cron": str(params.get("cron") or ""),
        "time_zone": str(params.get("time_zone") or ""),
        "workflow": str(params.get("workflow") or ""),
        "workflow_args": dict(params.get("input") or {}),
        "retries": int(params.get("retries") or 0),
        "secrets": secret_names(params.get("secrets")),
        "permission_mode": str(params.get("permission_mode") or "default"),
    }


__all__ = ["SchedulerMembers"]
