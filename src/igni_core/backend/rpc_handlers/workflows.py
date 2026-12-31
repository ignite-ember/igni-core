"""RPC handlers that discover, run, cancel and read back ``.igni/workflows/*.mjs`` runs.

The work is the :class:`~igni_core.backend.workflow_runner.WorkflowRunner`'s;
these handlers delegate and return the response model. The runner is a
context collaborator: each :class:`RpcRouter` builds one and hands it over
on :class:`RpcHandlerContext`.
"""

from __future__ import annotations

from igni_core.backend.docchain_approvals import signed_in_person
from igni_core.backend.rpc_binding import Correlation, rpc
from igni_core.backend.rpc_handlers.base import RpcHandler
from igni_core.backend.schemas_workflow_runs import (
    WorkflowEventsPage,
    WorkflowEventsRequest,
    WorkflowResumeRequest,
    WorkflowRetryRequest,
    WorkflowRunDetail,
    WorkflowRunGetRequest,
    WorkflowRunListRequest,
    WorkflowRunSummary,
)
from igni_core.backend.schemas_workflow_waits import (
    WorkflowAnswerRequest,
    WorkflowAnswerResponse,
    WorkflowWait,
    WorkflowWaitListRequest,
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
        ``workflow_failed``. ``secrets`` holds the run's shell commands to
        the named secrets only (the workflow's ``meta.secrets`` when left
        out). Fails when there is no such workflow, the workflow runtime is
        missing, or a named secret is not held.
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

        ``workflow_run_id`` is the run (from ``run_workflow``). A durable
        run that waits or needs attention is ended too. The workflow is asked
        to stop, then terminated after a grace period;
        its last ``workflow_event`` says it was cancelled. Returns
        ``cancelled: true`` when a live run was stopped, ``false`` when
        there was no such run or it had already ended, with the
        ``workflow_run_id`` asked about.
        """
        return args.answer(
            await self._ctx.workflows.cancel(
                args.workflow_run_id, session=self._ctx.backend.session
            )
        )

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

        Takes no arguments. Each run has its ``workflow_run_id``, ``name``,
        ``state``, when it started and ended, the phase it is in and the
        ``run_seq`` of its latest event. A session keeps its last 50 runs:
        starting another drops the oldest's events. A run keeps every event
        but its ``log`` lines past the first 2000, which are pushed live and
        not kept.
        """
        return self._ctx.workflows.list_runs(session=self._ctx.backend.session)

    @rpc(
        RpcMethod.LIST_WORKFLOW_EVENTS,
        duration=RpcDuration.INSTANT,
        args=WorkflowEventsRequest,
        scope=RpcScope.SESSION,
    )
    async def list_workflow_events(self, args: WorkflowEventsRequest) -> WorkflowEventsPage:
        """Read a workflow run's events after a point, oldest first.

        ``workflow_run_id`` is the run; ``since`` the ``run_seq`` of the
        last event already seen (0, the default, for all of them). At
        most 1000 events come back at once. Each event is the
        ``workflow_event`` push's payload as it was sent. Returns the ``events``, the run's ``state`` and
        ``last_seq``, and ``more`` when events past the last one returned
        are left. To follow a run without a gap or a repeat, listen to the
        pushes first, read from ``since``, then take only the pushes with a
        ``run_seq`` past the last one read; after a reconnect, read again
        from the last one seen. Fails when the session has no run by that
        id.
        """
        return self._ctx.workflows.read_events(session=self._ctx.backend.session, request=args)

    @rpc(
        RpcMethod.RETRY_WORKFLOW_RUN,
        correlate=Correlation(by="payload.workflow_run_id", source="result.workflow_run_id"),
        duration=RpcDuration.IO,
        args=WorkflowRetryRequest,
        scope=RpcScope.SESSION,
        streams=(PushChannel.WORKFLOW_EVENT,),
    )
    async def retry_workflow_run(self, args: WorkflowRetryRequest) -> WorkflowRunResponse:
        """Run an ended workflow run of this session again, from the top.

        ``workflow_run_id`` is the run; it must have failed, been cancelled
        or been interrupted. The new run starts with the same workflow and
        input, and its record names the old one (``retry_of``). Nothing the
        old run did is skipped or undone; ``resume_workflow_run`` continues a
        durable run instead.
        ``approvals`` is the new run's policy, as ``run_workflow`` takes it.
        Returns the new run's ``workflow_run_id`` and ``name``; its events
        follow as ``workflow_event`` pushes. Fails when the session has no
        run by that id, the run is still going or completed, or the
        workflow no longer exists.
        """
        result = await self._ctx.workflows.retry(request=args, session=self._ctx.backend.session)
        return result.to_response()

    @rpc(
        RpcMethod.RESUME_WORKFLOW_RUN,
        correlate=Correlation(by="payload.workflow_run_id", source="args.workflow_run_id"),
        duration=RpcDuration.IO,
        args=WorkflowResumeRequest,
        scope=RpcScope.SESSION,
        streams=(PushChannel.WORKFLOW_EVENT,),
    )
    async def resume_workflow_run(self, args: WorkflowResumeRequest) -> WorkflowRunResponse:
        """Continue a durable workflow run of this session from its last finished step.

        ``workflow_run_id`` is the run; it must be durable (``durable`` in
        ``get_workflow_run``) and have failed or need attention. Every step
        it finished keeps its result and is not worked again; a failed run's
        failed step is. ``steps`` decides about each step in the run's
        ``uncertain``, which igni stopped during: run it again, or take it as
        finished with a ``result``. To stop the run instead, cancel it.
        Returns the same ``workflow_run_id`` and ``name``; the run's events go
        on, from ``workflow_resumed``. Only a person decides this: the call
        is refused for an extension, and for a program that may not answer
        approvals. Fails when a step is left undecided, the script itself
        failed rather than a step, a secret the run names is no longer held,
        or the run was already continued.
        """
        result = await self._ctx.workflows.resume(request=args, session=self._ctx.backend.session)
        return result.to_response()

    @rpc(
        RpcMethod.LIST_WORKFLOW_WAITS,
        duration=RpcDuration.INSTANT,
        args=WorkflowWaitListRequest,
        scope=RpcScope.SESSION,
    )
    async def list_workflow_waits(self, args: WorkflowWaitListRequest) -> list[WorkflowWait]:
        """List what this session's durable workflow runs wait for, oldest first.

        Takes no arguments. Each question (``kind`` ``ask``) has its run's
        ``workflow_run_id`` and workflow ``name``, its ``key``, ``title``,
        whole ``body``, the ``options`` it takes and when it expires; answer
        it with ``answer_workflow_ask``. A ``wait`` is for the time ``until``.
        What is answered, expired or ended with its run is not listed.
        """
        return await self._ctx.workflows.waits(session=self._ctx.backend.session)

    @rpc(
        RpcMethod.ANSWER_WORKFLOW_ASK,
        correlate=Correlation(by="payload.workflow_run_id", source="args.workflow_run_id"),
        duration=RpcDuration.IO,
        args=WorkflowAnswerRequest,
        scope=RpcScope.SESSION,
        streams=(PushChannel.WORKFLOW_EVENT,),
    )
    async def answer_workflow_ask(self, args: WorkflowAnswerRequest) -> WorkflowAnswerResponse:
        """Answer a question a workflow run of this session put to the person.

        ``workflow_run_id`` and ``key`` name the question (from
        ``list_workflow_waits``), ``option`` is one of its ``options`` and
        ``comment`` anything to add. The first answer is the one kept, with
        who gave it and when, and the run goes on from it, also when it was
        put away meanwhile; its events follow as ``workflow_event`` pushes. It
        approves nothing else: a tool the run calls later is decided as ever.
        Only a person answers: the call is refused for an extension, and for
        a program that may not answer approvals. Fails when there is no such
        question, it takes no such option, it was already answered, its time
        has passed, or its run has ended.
        """
        backend = self._ctx.backend
        by = signed_in_person(backend.settings.auth.credentials_file)() or ""
        return await self._ctx.workflows.answer(request=args, session=backend.session, by=by)
