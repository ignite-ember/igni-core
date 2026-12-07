"""RPC handlers that discover, run, cancel and read back ``.igni/workflows/*.mjs`` runs.

The work is the :class:`~igni_core.backend.workflow_runner.WorkflowRunner`'s;
these handlers delegate and return the response model. The runner is a
context collaborator: each :class:`RpcRouter` builds one and hands it over
on :class:`RpcHandlerContext`.
"""

from __future__ import annotations

from igni_core.backend.rpc_binding import Correlation, rpc
from igni_core.backend.rpc_handlers.base import RpcHandler
from igni_core.backend.schemas_workflow_runs import (
    WorkflowEventsPage,
    WorkflowEventsRequest,
    WorkflowRunDetail,
    WorkflowRunGetRequest,
    WorkflowRunListRequest,
    WorkflowRunSummary,
)
from igni_core.backend.schemas_workflows import (
    WorkflowCancelRequest,
    WorkflowCancelResponse,
    WorkflowListItem,
    WorkflowListRequest,
    WorkflowRunRequest,
    WorkflowRunResponse,
)
from igni_core.protocol.rpc import RpcDuration, RpcMethod, RpcScope
from igni_core.protocol.schemas.enums import PushChannel


class WorkflowsRpcHandler(RpcHandler):
    """Discover, run, cancel and read back workflows in this session.

    ``run_workflow`` returns the ``workflow_run_id`` at once; the FE
    folds the ``workflow_event`` pushes that follow into a chat item
    keyed by that id. RPCs arrive already routed to their session, so
    the run belongs to ``ctx.backend.session``.
    """

    @rpc(
        RpcMethod.LIST_WORKFLOWS,
        duration=RpcDuration.IO,
        args=WorkflowListRequest,
        scope=RpcScope.SESSION,
    )
    async def list_workflows(self, args: WorkflowListRequest) -> list[WorkflowListItem]:
        """List the workflows this session's project can run.

        Takes no arguments (any it is sent are ignored). Returns each workflow in
        ``.igni/workflows/*.mjs`` (a project's shadowing the person's own
        of the same name), sorted by name: its ``name``, ``description``,
        ``whenToUse``, ``phases`` and ``path``. A file whose metadata cannot
        be read is left out.
        """
        return [env.to_list_item() for env in await self._ctx.workflows.list_workflows()]

    @rpc(
        RpcMethod.RUN_WORKFLOW,
        correlate=Correlation(by="payload.workflow_run_id", source="result.workflow_run_id"),
        duration=RpcDuration.IO,
        args=WorkflowRunRequest,
        scope=RpcScope.SESSION,
        streams=(PushChannel.WORKFLOW_EVENT,),
    )
    async def run_workflow(self, args: WorkflowRunRequest) -> WorkflowRunResponse:
        """Start a workflow in this session and return its run id at once.

        ``name`` is the workflow (from ``list_workflows``); ``args`` its
        input, a JSON object the workflow reads as it defines. Returns the
        ``workflow_run_id`` and ``name``. The run goes on in the
        background: each step it takes is pushed as ``workflow_event``
        carrying that id, ending with ``workflow_completed`` or
        ``workflow_failed``. Fails when there is no such workflow or the
        workflow runtime is missing.
        """
        # The session this call was routed to, read per call rather than bound at build.
        result = await self._ctx.workflows.run(request=args, session=self._ctx.backend.session)
        return result.to_response()

    @rpc(
        RpcMethod.CANCEL_WORKFLOW,
        correlate=Correlation(by="payload.workflow_run_id", source="args.workflow_run_id"),
        duration=RpcDuration.IO,
        args=WorkflowCancelRequest,
        scope=RpcScope.SESSION,
        streams=(PushChannel.WORKFLOW_EVENT,),
    )
    async def cancel_workflow(self, args: WorkflowCancelRequest) -> WorkflowCancelResponse:
        """Stop a running workflow of this session.

        ``workflow_run_id`` is the run (from ``run_workflow``). The
        workflow is asked to stop, then terminated after a grace period;
        its last ``workflow_event`` says it was cancelled. Returns
        ``cancelled: true`` when a live run was stopped, ``false`` when
        there was no such run or it had already ended, with the
        ``workflow_run_id`` asked about.
        """
        return args.answer(await self._ctx.workflows.cancel(args.workflow_run_id))

    @rpc(
        RpcMethod.GET_WORKFLOW_RUN,
        duration=RpcDuration.INSTANT,
        args=WorkflowRunGetRequest,
        scope=RpcScope.SESSION,
    )
    async def get_workflow_run(self, args: WorkflowRunGetRequest) -> WorkflowRunDetail:
        """Read one workflow run of this session, as far as it has gone.

        ``workflow_run_id`` is the run (from ``run_workflow`` or
        ``list_workflow_runs``). Returns its ``name``, the ``args`` it was
        started with, its ``state``, the phase it is in, every phase it
        entered, every ``agent()`` call with its label, agent, state and
        timings, the lines it logged, and its ``result`` or ``error`` once
        it ended. ``last_seq`` is the ``run_seq`` of the latest event the
        report includes: the ``workflow_event`` pushes after it carry a
        higher one, so a client that attaches late reads this, then folds
        in only the pushes past ``last_seq``. Fails when the session has no
        run by that id.
        """
        return self._ctx.workflows.read_run(
            session=self._ctx.backend.session, workflow_run_id=args.workflow_run_id
        )

    @rpc(
        RpcMethod.LIST_WORKFLOW_RUNS,
        duration=RpcDuration.INSTANT,
        args=WorkflowRunListRequest,
        scope=RpcScope.SESSION,
    )
    async def list_workflow_runs(self, args: WorkflowRunListRequest) -> list[WorkflowRunSummary]:
        """List this session's workflow runs, newest first.

        ``limit`` caps how many (20 when left out, 200 at most). Each run
        has its ``workflow_run_id``, ``name``, ``state``, when it started
        and ended, the phase it is in and the ``run_seq`` of its latest
        event. A session keeps every run it started, with every event, for
        as long as the session itself is kept.
        """
        return self._ctx.workflows.list_runs(session=self._ctx.backend.session, limit=args.limit)

    @rpc(
        RpcMethod.LIST_WORKFLOW_EVENTS,
        duration=RpcDuration.INSTANT,
        args=WorkflowEventsRequest,
        scope=RpcScope.SESSION,
    )
    async def list_workflow_events(self, args: WorkflowEventsRequest) -> WorkflowEventsPage:
        """Read a workflow run's events after a point, oldest first.

        ``workflow_run_id`` is the run; ``since`` the ``run_seq`` of the
        last event already seen (0, the default, for all of them);
        ``limit`` caps how many come back (500 when left out, 2000 at
        most). Each event is the ``workflow_event`` push's payload as it
        was sent. Returns the ``events``, the run's ``state`` and
        ``last_seq``, and ``more`` when events past the last one returned
        are left. To follow a run without a gap or a repeat, listen to the
        pushes first, read from ``since``, then take only the pushes with a
        ``run_seq`` past the last one read; after a reconnect, read again
        from the last one seen. Fails when the session has no run by that
        id.
        """
        return self._ctx.workflows.read_events(session=self._ctx.backend.session, request=args)
