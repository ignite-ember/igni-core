"""Cross-thread push-notification bridge.

The BE's tools + subscribers can fire from arbitrary threads: the
shell reader thread, the file-edit listener thread, the orchestrate
progress callback. ``transport.send`` is async and must run on the
event loop. :class:`PushNotificationBridge` centralises the
loop-affinity + coroutine-scheduling boilerplate that used to live
as five separate nested closures inside ``__main__._run``.

Every push is built by one of the typed factories in
:mod:`igni_core.protocol.schemas.push` — the channel and its payload
model are bound together there, so no producer here can pair the
wrong payload with the wrong channel, and no raw ``dict`` literal
flows across the wire.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable, MutableSequence

from igni_core.backend.schemas_sessions import TransportLike
from igni_core.backend.schemas_workflow_events import WorkflowEventRecord
from igni_core.backend.server import BackendServer
from igni_core.backend.workspace_trust_controller import WorkspaceTrustStatus
from igni_core.core.activity import background
from igni_core.core.broadcast_schema import BroadcastEvent
from igni_core.core.hitl.models import DetailUpdate
from igni_core.core.run_context import CURRENT_RUN_ID, CURRENT_RUN_SESSION_ID
from igni_core.core.scheduler.launcher import ScheduledRunLauncher
from igni_core.core.scheduler.run_event import ScheduledRunEvent
from igni_core.core.tools.edit import (
    FileEditNotifier,
    default_file_edit_notifier,
)
from igni_core.core.tools.orchestrate_events import OrchestrateEvent
from igni_core.core.tools.process_events import (
    ProcessExitEvent,
    ProcessLineEvent,
    ProcessStartEvent,
)
from igni_core.core.tools.process_supervisor import ProcessSupervisor
from igni_core.notifications.schemas import NotificationCounts, NotificationsChanged
from igni_core.protocol import messages as msg
from igni_core.protocol.schemas.enums import PushChannel
from igni_core.protocol.schemas.push_payloads import (
    BackgroundProcessDonePayload,
    FileEditedPayload,
    FilesChangedPayload,
    LoginResultPayload,
    LoginStatusPayload,
    ProcessExitedPayload,
    ProcessLinePayload,
    ProcessStartedPayload,
    SchedulerCompletedPayload,
    SchedulerStartedPayload,
    SessionNamedPayload,
)

logger = logging.getLogger(__name__)

#: Builds the launcher of a backend's project: a session of the pool for each run.
LauncherFactory = Callable[[BackendServer], ScheduledRunLauncher]


class PushNotificationBridge:
    """Wraps a transport + event loop, exposing every push channel
    as a bound method with a typed payload.

    Constructed once during BE boot. The transport it stamps
    through can be replaced per-runtime via :meth:`for_transport`
    (used by :class:`SessionRuntimeFactory` when a pooled runtime's
    ``SessionStampingTransport`` needs to carry its own session id
    on broadcasts).
    """

    def __init__(
        self,
        *,
        transport: TransportLike,
        loop: asyncio.AbstractEventLoop | None,
        queue: MutableSequence[str],
        file_edit_notifier: FileEditNotifier | None = None,
    ) -> None:
        self._transport = transport
        self._loop = loop
        self._queue = queue
        # Fall back to the module-level default so a bridge
        # constructed without an explicit notifier still binds to
        # the same instance ``IgniEditTools`` uses by default. This
        # preserves the shared-instance invariant (both sides
        # observe the same listener) with zero call-site churn.
        self._file_edit_notifier = file_edit_notifier or default_file_edit_notifier
        # How many runtimes the BE is hosting right now. Default
        # ``1`` = "this bridge's session is the only one", which is
        # true for every bridge built before the pool exists and for
        # the whole single-window life of the process. See
        # :meth:`set_live_session_count` for why the count is the
        # thing that gates conversation injection.
        self._live_session_count: Callable[[], int] = lambda: 1
        # What starts a project's scheduled runs, once the pool exists.
        self._launchers: LauncherFactory | None = None

    @classmethod
    def wired(
        cls, *, transport: TransportLike, loop: asyncio.AbstractEventLoop, backend: BackendServer
    ) -> PushNotificationBridge:
        """The boot session's bridge, every push channel bound.

        Its queue is the backend's durable one, so what a previous
        backend left waiting is in it already.
        """
        queue = backend.message_queue
        bridge = cls(transport=transport, loop=loop, queue=queue)
        backend.wire_queue_hook(queue)
        bridge.wire_all(backend)
        return bridge

    # ── Runtime binding ─────────────────────────────────────────

    def set_live_session_count(self, probe: Callable[[], int]) -> None:
        """Wire the "how many sessions is this BE hosting" probe.

        Called by :class:`BackendApp` once the pool exists. Only
        :meth:`_on_process_done` reads it — see the comment there for
        what it protects.
        """
        self._live_session_count = probe

    def for_transport(
        self, transport: TransportLike, *, queue: MutableSequence[str]
    ) -> PushNotificationBridge:
        """Sub-bridge bound to a different transport (typically a
        :class:`SessionStampingTransport` for a pooled runtime). The
        loop + file-edit notifier references are shared with the
        parent bridge.

        ``queue`` is never shared. The queue is a conversation —
        whatever is appended to it is injected as a synthetic user
        message on the owning session's next turn — so a sub-bridge
        that kept the parent's list would speak into the boot session
        no matter which window it belongs to. Callers pass the
        runtime's own queue."""
        sub = PushNotificationBridge(
            transport=transport,
            loop=self._loop,
            queue=queue,
            file_edit_notifier=self._file_edit_notifier,
        )
        sub.set_live_session_count(self._live_session_count)
        if self._launchers is not None:
            sub.bind_scheduled_runs(self._launchers)
        return sub

    # ── Login channel ────────────────────────────────────────────

    async def on_login_status(self, text: str, flow_id: str = "") -> None:
        await self._transport.send(
            msg.push_login_status(LoginStatusPayload(text=text, flow_id=flow_id))
        )

    async def on_login_result(self, success: bool, result: str, flow_id: str = "") -> None:
        await self._transport.send(
            msg.push_login_result(
                LoginResultPayload(success=success, result=result, flow_id=flow_id)
            )
        )

    # ── Scheduler channel ────────────────────────────────────────

    def _on_scheduler_started(self, event: ScheduledRunEvent) -> None:
        payload = SchedulerStartedPayload(
            task_id=event.task_id,
            description=event.description,
            session_id=event.session_id,
            run_id=event.run_id,
            fired_at=event.fired_at.isoformat() if event.fired_at else "",
        )
        # A message to the windows: too short to count as busy.
        background.daemon(self._transport.send(msg.push_scheduler_started(payload)), name="push")

    def _on_scheduler_completed(self, event: ScheduledRunEvent) -> None:
        """Publish a scheduled task's outcome, with the session its run ran in.

        ``result`` is the run's answer, or why it failed; with no detail it
        says ``completed`` or ``failed``.
        """
        payload = SchedulerCompletedPayload(
            task_id=event.task_id,
            description=event.description,
            result=event.detail if event.detail else ("completed" if event.succeeded else "failed"),
            session_id=event.session_id,
            run_id=event.run_id,
            outcome=event.outcome.value,
        )
        background.daemon(self._transport.send(msg.push_scheduler_completed(payload)), name="push")

    def bind_scheduled_runs(self, launchers: LauncherFactory) -> None:
        """Start each project's runs with ``launchers``: a session of the pool per run."""
        self._launchers = launchers

    def start_scheduler(self, backend: BackendServer) -> None:
        """Kick off the scheduled-task poller with our push callbacks, its runs
        started by the bound launcher (a session each) when the pool is there."""
        launchers = self._launchers
        backend.controllers.loop.scheduler.start(
            on_task_started=self._on_scheduler_started,
            on_task_completed=self._on_scheduler_completed,
            launcher=launchers(backend) if launchers is not None else None,
        )

    # ── Background-process channel ──────────────────────────────

    def bind_to_process_supervisor(self, supervisor: ProcessSupervisor) -> None:
        """Subscribe our per-line / start / exit handlers on the
        process registry bus of ``supervisor`` — the one the backend
        process shares. Idempotent-safe: the bus uses an append-only
        subscriber list.

        Post-split (see ``process_supervisor.py`` module docstring)
        the bus lives on
        :class:`~igni_core.core.tools.process_registry.ProcessRegistry`
        rather than on the supervisor — event emission co-locates
        with the state that emits it.

        The bus hands every subscriber the typed event model for the
        event it registered against, so a handler reads
        ``event.pid`` / ``event.line`` directly and no mapping is
        built anywhere on the way.
        """
        bus = supervisor.registry.bus
        bus.on("start", self._on_process_started)
        bus.on("line", self._on_process_line)
        bus.on("exit", self._on_process_exited)
        bus.on("exit", self._on_process_done)

    def _on_process_started(self, event: ProcessStartEvent) -> None:
        payload = ProcessStartedPayload(pid=event.pid, cmd=event.cmd, started_at=event.started_at)
        self._schedule_push(msg.push_process_started(payload))

    def _on_process_line(self, event: ProcessLineEvent) -> None:
        payload = ProcessLinePayload(pid=event.pid, line=event.line)
        self._schedule_push(msg.push_process_line(payload))

    def _on_process_exited(self, event: ProcessExitEvent) -> None:
        payload = ProcessExitedPayload(
            pid=event.pid,
            cmd=event.cmd,
            exit_code=event.exit_code,
            duration_seconds=event.duration_seconds,
        )
        self._schedule_push(msg.push_process_exited(payload))

    def _on_process_done(self, event: ProcessExitEvent) -> None:
        """Long-form background-process completion notice + queue
        injection. The queue-injected text lands as a synthetic
        user message on the next tool result so the agent reacts to
        the completion naturally."""
        status = "succeeded" if event.exit_code == 0 else f"failed (exit {event.exit_code})"
        # Include a one-line hint pointing at ``read_process_output``
        # so the agent knows it can pull more than the 40-line tail.
        hint = f"For more output: read_process_output({event.pid}, tail=N)"
        if event.output_tail:
            msg_text = (
                f"BACKGROUND PROCESS COMPLETED\n"
                f"PID {event.pid}: {event.cmd}\n"
                f"Status: {status}  ·  Duration: {event.duration_seconds:.1f}s\n\n"
                f"Last output (tail):\n{event.output_tail}\n\n{hint}"
            )
        else:
            msg_text = (
                f"BACKGROUND PROCESS COMPLETED\n"
                f"PID {event.pid}: {event.cmd}\n"
                f"Status: {status}  ·  Duration: {event.duration_seconds:.1f}s\n\n{hint}"
            )
        # The FE push below is addressed to a pid, so it is always
        # safe. The queue append is not: it becomes a synthetic user
        # message in THIS bridge's conversation, and the process bus
        # is process-wide (one supervisor for every session in the BE
        # — see ``bind_to_process_supervisor``).
        # Only the boot bridge subscribes, so with a pool live, a
        # build finishing in one window was narrated into the boot
        # session's conversation — a different window, potentially a
        # different repository (a pooled runtime can be attached to
        # its own ``project_dir``). There is no owner on the event to
        # check against, so the only sound rule left is: inject only
        # when there is exactly one conversation it could belong to.
        # The watcher panel still gets the completion either way.
        if self._live_session_count() <= 1:
            self._queue.append(msg_text)
        else:
            logger.debug(
                "pid %s completed while %d sessions are live; "
                "skipping conversation injection (no owner on the event)",
                event.pid,
                self._live_session_count(),
            )
        payload = BackgroundProcessDonePayload(
            pid=event.pid,
            cmd=event.cmd,
            exit_code=event.exit_code,
            duration_seconds=event.duration_seconds,
        )
        self._schedule_push(msg.push_background_process_done(payload))

    # ── File-edit channel ───────────────────────────────────────

    def bind_to_file_edit_listener(self) -> None:
        """Register our path-forwarding callback with the shared
        :class:`FileEditNotifier`. The notifier reference was
        captured at construction time — see ``__init__``."""
        self._file_edit_notifier.set_listener(self._on_file_edited)

    def _on_file_edited(self, abs_path: str) -> None:
        payload = FileEditedPayload(path=abs_path)
        self._schedule_push(msg.push_file_edited(payload))

    # ── Broadcast bus ───────────────────────────────────────────

    def bind_to_broadcast_bus(self, backend: BackendServer) -> None:
        """Wire the backend's broadcast bus to fan every broadcast
        out as a :class:`PushNotification` stamped for this bridge's
        transport. Pooled runtimes bind a bridge whose transport is
        their :class:`SessionStampingTransport` so ``session_id`` is
        auto-stamped on every push.

        Uses :meth:`BackendServer.register_broadcast` — no reach
        into ``backend._session.broadcast_bus`` — so the seam is
        typed at BackendServer, not scattered across coordinators.
        """
        backend.register_broadcast(self._on_broadcast)

    def _on_broadcast(self, event: BroadcastEvent) -> None:
        """Sync-callable broadcast handler (session.broadcast is
        sync and may be called from a tool-call context that isn't
        itself awaiting). We hop onto the loop via
        ``call_soon_threadsafe``.

        The event is serialised here, at the transport boundary."""
        self._schedule_push(msg.push_on(event.channel, event.to_payload()))

    # ── Orchestrate progress ────────────────────────────────────

    def on_orchestrate_progress(self, event: OrchestrateEvent) -> None:
        """Forward one orchestrate sub-agent event onto
        ``orchestrate_event``. Kept sync — the tool fires it from
        inside a run without awaiting.

        The event arrives as the model it is; this is where it
        becomes a wire payload, so the shape is produced once rather
        than at each emit site.

        The payload shape belongs to the orchestrate events, not to
        the push wire — hence the open channel rather than one of the
        typed factories above."""
        self._schedule_push(
            msg.push_on(
                PushChannel.ORCHESTRATE_EVENT,
                event.model_dump(by_alias=True, exclude_none=True),
            )
        )

    # ── Session naming ──────────────────────────────────────────

    async def on_session_named(self, session_id: str, name: str) -> None:
        payload = SessionNamedPayload(session_id=session_id, name=name)
        await self._transport.send(msg.push_session_named(payload))

    # ── Composite wiring ────────────────────────────────────────

    def wire_all(self, backend: BackendServer) -> None:
        """One call = every push channel bound to its source.
        Called by :meth:`wired` after backend + session are
        up. Individual ``bind_*`` methods stay public so tests can
        wire selectively."""
        self.bind_to_process_supervisor(backend.supervisor)
        self.bind_to_file_edit_listener()
        backend.wire_orchestrate_progress(self.on_orchestrate_progress)
        self.bind_to_broadcast_bus(backend)

    def notifications_changed(self, change: NotificationsChanged | NotificationCounts) -> None:
        """The floor's unread counts, after either path moved them, and why.

        The floor's centre hands over the whole change — the counts and
        what moved them — so a client can say *why* its badge moved and
        not only that it did. A caller that holds the counts alone hands
        those over instead, and the counts alone are what goes out.
        """
        payload = (
            {"counts": change.model_dump()}
            if isinstance(change, NotificationCounts)
            else change.model_dump()
        )
        self._schedule_push(msg.push_on(PushChannel.NOTIFICATIONS_CHANGED, payload))

    def workspace_trust(self, status: WorkspaceTrustStatus) -> None:
        """The folder's workspace-trust status, after an answer (or when a
        window must ask): every window showing the trust dialog for that
        folder closes it, or opens it when ``state`` is ``ask``."""
        self._schedule_push(msg.push_on(PushChannel.WORKSPACE_TRUST_REQUIRED, status.model_dump()))

    def files_changed(self) -> None:
        """The project's file list moved: a window showing it fetches it again."""
        self._schedule_push(msg.push_files_changed(FilesChangedPayload()))

    def has_windows(self) -> bool:
        """Whether any window is connected to hear a push."""
        count = getattr(self._transport, "client_count", None)
        return not isinstance(count, int) or count > 0

    def workflow_event(self, record: WorkflowEventRecord, *, session_id: str = "") -> None:
        """One event of a running workflow, for every window and program
        attached, each folding it into that run's chat item.

        ``session_id`` is the run's session: without it the push would be
        stamped with whichever chat the backend shows when it is sent.
        """
        push = msg.push_on(PushChannel.WORKFLOW_EVENT, record.model_dump())
        if session_id:
            push = push.model_copy(update={"session_id": session_id})
        self._schedule_push(push)

    # ── Run-scoped messages ─────────────────────────────────────

    def run_paused(self, paused: msg.RunPaused) -> None:
        """A run paused for the person's approval.

        A plain server message, not a push: the windows read
        ``run_paused`` where they read the chat's own pauses, and
        answer it with ``hitl_response`` — the same card, the same
        answer. A workflow's agent call has no chat run of its own to
        stream on (campaign R664), so its question goes out this way.
        """
        self._schedule_message(paused)

    def requirement_details(self, update: DetailUpdate) -> None:
        """A better explanation for a question already on screen."""
        self._schedule_message(
            msg.RequirementDetails(requirement_id=update.requirement_id, details=update.details)
        )

    # ── Private helpers ─────────────────────────────────────────

    def _schedule_push(self, push: msg.PushNotification) -> None:
        """Hop onto the running loop and send a
        :class:`PushNotification`. Safe to call from any thread —
        the reader thread + the file-edit listener thread + the
        orchestrate progress thread all end up here.

        The push arrives already built: the channel and its payload
        were bound together by the factory that made it, so there is
        nothing left to pair up here."""

        # Read here, in the caller's context: the hop onto the loop loses it.
        run_id = CURRENT_RUN_ID.get()
        if run_id and not push.run_id:
            # The push belongs to the run that raised it, so a client can
            # fold it into that run's item. A push that already names a
            # run keeps the one it names.
            push = push.model_copy(update={"run_id": run_id})
        run_session_id = CURRENT_RUN_SESSION_ID.get()
        if run_session_id and not push.session_id:
            # Its chat is the run's, not whichever chat the session shows
            # by the time the stamping transport sends it.
            push = push.model_copy(update={"session_id": run_session_id})

        def _send() -> None:
            # A message to the windows: too short to count as busy.
            background.daemon(self._transport.send(push), name=f"push-{push.channel}")

        # Event loop closed during shutdown — drop the push instead
        # of crashing the callback thread. ``loop`` is optional so
        # test harnesses that only exercise sync RPC handlers can
        # construct the bridge without a running loop.
        if self._loop is None:
            return
        with contextlib.suppress(RuntimeError):
            self._loop.call_soon_threadsafe(_send)

    def _schedule_message(self, message: msg.Message) -> None:
        """Hop onto the running loop and send a plain server message.

        The same contract as :meth:`_schedule_push`, for the messages
        that are not pushes: the windows read them where they read the
        chat's own, and they carry no channel of their own.
        """

        def _send() -> None:
            # A message to the windows: too short to count as busy.
            background.daemon(self._transport.send(message), name="message")

        # Event loop closed during shutdown — drop the message instead
        # of crashing the caller. See :meth:`_schedule_push`.
        if self._loop is None:
            return
        with contextlib.suppress(RuntimeError):
            self._loop.call_soon_threadsafe(_send)
