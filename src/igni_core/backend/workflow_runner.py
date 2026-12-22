"""Workflow runner — run ``.igni/workflows/*.mjs`` through one RPC router.

:class:`WorkflowRunner` starts, cancels, reads back and closes the runs
started through one :class:`RpcRouter`. It finds a workflow with
:class:`WorkflowDiscovery`, spawns it with :class:`WorkflowRuntime`, and
admits the resulting :class:`WorkflowRun` to a
:class:`WorkflowRunRegistry`, which keeps it until it ends.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from igni_core.backend.schemas_workflow_runs import (
    RETRYABLE_STATES,
    WorkflowEventsPage,
    WorkflowEventsRequest,
    WorkflowRetryRequest,
    WorkflowRunDetail,
    WorkflowRunSummary,
)
from igni_core.backend.schemas_workflows import (
    WorkflowCancelOutcome,
    WorkflowMetaEnvelope,
    WorkflowRunIdentity,
    WorkflowRunRequest,
    WorkflowStartResult,
)
from igni_core.backend.workflow_discovery import WorkflowDiscovery
from igni_core.backend.workflow_run import WorkflowRun
from igni_core.backend.workflow_run_reader import WorkflowRunReader
from igni_core.backend.workflow_run_registry import WorkflowRunRegistry
from igni_core.backend.workflow_run_retention import WorkflowRunRetention
from igni_core.backend.workflow_runtime_process import RUNTIME_PATH, WorkflowRuntime
from igni_core.core.activity.background import BackgroundTasks
from igni_core.core.config.group_policy.gate import RunGate
from igni_core.core.config.organisation_policy import OrganisationPolicy
from igni_core.core.sandbox_approvals.in_effect import ApprovalsInEffect
from igni_core.core.shell_secrets.holder import ShellSecrets
from igni_core.core.shell_secrets.use_report import SecretUseReporter

if TYPE_CHECKING:
    from igni_core.backend.push_bridge import PushNotificationBridge
    from igni_core.core.session.core import Session


class WorkflowRunner:
    """Start, cancel and close the workflow runs of one router.

    Each :class:`RpcRouter` builds one and hands it to the RPC handlers on
    :class:`RpcHandlerContext`. The session a run belongs to is given per
    call, because each RPC is routed to its session as it arrives.
    """

    def __init__(
        self,
        *,
        discovery: WorkflowDiscovery,
        runtime: WorkflowRuntime,
        push: PushNotificationBridge,
        registry: WorkflowRunRegistry,
        gate: RunGate,
    ) -> None:
        self._discovery = discovery
        self._runtime = runtime
        self._push = push
        self._registry = registry
        self._reader = WorkflowRunReader(registry)
        self._retention = WorkflowRunRetention()
        # The run gate of the backend process: while it is closed, no
        # workflow run may start an agent call.
        self._gate = gate

    @classmethod
    def for_project(
        cls,
        *,
        project_dir: Path,
        push: PushNotificationBridge,
        gate: RunGate,
        group_dir: Callable[[], Path | None] | None = None,
    ) -> WorkflowRunner:
        runtime = WorkflowRuntime(runtime_path=RUNTIME_PATH, cwd=project_dir)
        return cls(
            discovery=WorkflowDiscovery.for_project(
                project_dir, group_dir=group_dir, runtime=runtime
            ),
            runtime=runtime,
            push=push,
            registry=WorkflowRunRegistry(tasks=BackgroundTasks.shared()),
            gate=gate,
        )

    async def list_workflows(self) -> list[WorkflowMetaEnvelope]:
        """The workflows there are; igni server is told those that name secrets."""
        found = await self._discovery.list_workflows()
        SecretUseReporter.shared().workflows([(env.meta.name, env.meta.secrets) for env in found])
        return found

    def is_live(self, workflow_run_id: str) -> bool:
        return workflow_run_id in self._registry

    def has_live_runs(self) -> bool:
        return len(self._registry) > 0

    async def run(
        self, *, request: WorkflowRunRequest, session: Session, retry_of: str = ""
    ) -> WorkflowStartResult:
        """Start a run and return its id at once; its events follow as pushes.

        The FE creates a ``ChatItem`` keyed by the id and folds the
        ``workflow_event`` pushes into it.
        """
        # Before the lookup: without node every probe fails, and the person
        # would be told the workflow does not exist.
        refusal = self._runtime.preflight()
        if refusal is not None:
            return refusal
        envelope = await self._discovery.resolve(request.name)
        if envelope is None:
            return self._discovery.refuse_missing(request.name)

        self._retention.make_room(
            session, {run.identity.workflow_run_id for run in self._registry.live()}
        )
        identity = WorkflowRunIdentity.new(request.name)
        approvals = None
        if request.approvals is not None:
            OrganisationPolicy.refresh(session.settings)
            why = ApprovalsInEffect.run_refusal(request.approvals)
            if why is not None:
                return WorkflowStartResult.approvals_refused(why)
            approvals = ApprovalsInEffect.grant(request.approvals, identity.workflow_run_id)
        secrets = request.secrets if request.secrets is not None else envelope.meta.secrets
        missing = ShellSecrets.missing(secrets or [])
        if missing:
            return WorkflowStartResult.secrets_missing(missing)
        process = await self._runtime.start(
            identity,
            envelope,
            session_id=session.session_id,
            args=request.args,
            retry_of=retry_of,
            secrets=secrets,
        )
        self._registry.admit(
            WorkflowRun.for_session(
                identity=identity,
                process=process,
                session=session,
                push=self._push,
                gate=self._gate,
                approvals=approvals,
                secrets=secrets,
            )
        )
        return WorkflowStartResult.started(identity)

    async def retry(
        self, *, request: WorkflowRetryRequest, session: Session
    ) -> WorkflowStartResult:
        """Run an ended run again from the top, with its workflow and input; ``ValueError`` if it may not."""
        old = self._reader.get(session, request.workflow_run_id)
        if old.state not in RETRYABLE_STATES:
            raise ValueError(
                f"workflow run {request.workflow_run_id} is {old.state}; only a failed, "
                "cancelled or interrupted run is tried again"
            )
        again = WorkflowRunRequest(
            name=old.name, args=old.args, approvals=request.approvals, secrets=old.secrets
        )
        return await self.run(request=again, session=session, retry_of=old.workflow_run_id)

    async def cancel(self, workflow_run_id: str) -> WorkflowCancelOutcome:
        return await self._registry.cancel(workflow_run_id)

    def read_run(self, *, session: Session, workflow_run_id: str) -> WorkflowRunDetail:
        """One run of ``session`` as far as it has gone; raises ``LookupError`` for none."""
        return self._reader.get(session, workflow_run_id)

    def list_runs(self, *, session: Session) -> list[WorkflowRunSummary]:
        """The runs of ``session``, newest first."""
        return self._reader.runs(session)

    def read_events(
        self, *, session: Session, request: WorkflowEventsRequest
    ) -> WorkflowEventsPage:
        """A run's events after a point; raises ``LookupError`` for no such run."""
        return self._reader.events(session, request)

    async def close(self) -> None:
        """Cancel every live run and wait for each to end."""
        await self._registry.cancel_all()
