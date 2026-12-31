"""Backend server — the composition root and typed facade of one session.

:class:`BackendServer` builds the session's collaborators through
:class:`BackendBootstrap`, builds every sub-controller once through
:class:`ControllerRegistry`, and exposes the :class:`Controllers` bag
as :attr:`BackendServer.controllers`.

The methods on the class are the duck-typed surface the message
dispatcher, push bridge, session pool and host services call (and the
test fakes implement). Each is a one-line delegate; logic lives on the
controllers. Callers with a single use reach the controller directly
(``backend.controllers.<name>.<method>()``).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Iterable, MutableSequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from igni_core.backend.activity import SessionActivity
from igni_core.backend.backend_bootstrap import BackendBootstrap
from igni_core.backend.command_handler import CommandHandler
from igni_core.backend.controller_registry import ControllerRegistry, Controllers
from igni_core.backend.plan_approval_by_mode import PlanApprovalByMode
from igni_core.backend.schemas_hitl import HitlAnswerCheck
from igni_core.backend.schemas_sessions import AutoNameResult
from igni_core.backend.schemas_visualization import (
    VisualizationAction,
    VisualizationActionResult,
    VisualizationVerdictResult,
)
from igni_core.backend.session_database import SessionDatabase
from igni_core.backend.workspace_trust_controller import WorkspaceTrustController, reload_settings
from igni_core.core.broadcast_schema import BroadcastSink
from igni_core.core.config.group_policy.gate import RunGate
from igni_core.core.mcp.hints import ToolHintsRegistry
from igni_core.core.prompts.contributions import PromptContributions
from igni_core.core.prompts.loader import PromptLoader
from igni_core.core.sandbox_approvals.in_effect import ApprovalsInEffect
from igni_core.core.session.event_log_schema import (
    SessionEvent,
    SessionEventAppendResult,
    SessionEventDraft,
    SessionEventKind,
)
from igni_core.core.session.schemas import PersistResult
from igni_core.core.tools.process_supervisor import ProcessSupervisor
from igni_core.core.tools.process_supervisor_locator import SupervisorLocator
from igni_core.core.tools.visualization_verdicts import VERDICTS
from igni_core.core.workflows.store import WorkflowStore
from igni_core.protocol import messages as msg

if TYPE_CHECKING:
    from igni_core.backend.schemas_context import (
        InterruptedRun,
        PendingMessage,
        TruncateHistoryResult,
    )
    from igni_core.backend.schemas_history import ChatSearchHit, ChatTurn, GlobalChatSearchHit
    from igni_core.backend.schemas_loop import LoopStatusSnapshot
    from igni_core.backend.schemas_mcp import MCPServerSnapshot, MCPServerSummary
    from igni_core.backend.schemas_panels import (
        HookEntryView,
        OutputStylesResult,
        PromoteEphemeralResult,
        SlashCommandEntry,
    )
    from igni_core.backend.schemas_plan import LatestPlanResult
    from igni_core.backend.schemas_rpc import GroupPolicyPackResult
    from igni_core.backend.server_files import ReadFileBytesResult, ReadFileResult
    from igni_core.backend.server_processes import ProcessRow
    from igni_core.backend.session_pool import SessionRuntime
    from igni_core.core.agents import AgentInfo
    from igni_core.core.config.settings import Settings
    from igni_core.core.mcp.client import MCPClientManager
    from igni_core.core.plugins.models import MarketplaceInfo, PluginInfo
    from igni_core.core.scheduler.models import ScheduledTask
    from igni_core.core.session.core import Session
    from igni_core.core.session.queued_messages import DurableMessageQueue
    from igni_core.core.session.schemas import ContextBreakdown, McpServerStatus
    from igni_core.core.skills import SkillPool
    from igni_core.core.skills.parser import SkillInfo
    from igni_core.core.tools.orchestrate_contracts import OnProgress
    from igni_core.core.tools.todo import TodoItemWire
    from igni_core.core.tools.visualization_verdicts import VisualizationVerdict
    from igni_core.core.utils.media_schemas import MediaAttachments

logger = logging.getLogger(__name__)


class BackendServer:
    """One session's composition root: the session, its settings, the
    controllers built over them, and the durable message queue."""

    def __init__(
        self,
        settings: Settings,
        project_dir: Path | None = None,
        resume_session_id: str | None = None,
        additional_dirs: list[Path] | None = None,
        contributions: PromptContributions | None = None,
        prompt_loader: PromptLoader | None = None,
        supervisors: SupervisorLocator | None = None,
        gate: RunGate | None = None,
        tool_hints: ToolHintsRegistry | None = None,
    ) -> None:
        # The supervisor this backend process shares. The backend's
        # composition root builds one locator per process and hands it
        # here; a server built on its own gets a locator of its own,
        # with its own supervisor.
        self._supervisors = supervisors if supervisors is not None else SupervisorLocator()
        # Whether this process may run agent sessions. The composition
        # root builds one gate and hands it over, so the settings loader
        # that closes it and the controllers that read it are looking at
        # the same one; a server built on its own gets an open gate.
        self._gate = gate if gate is not None else RunGate()
        bootstrap = BackendBootstrap(
            settings=settings,
            project_dir=project_dir,
            resume_session_id=resume_session_id,
            additional_dirs=additional_dirs,
            contributions=contributions,
            prompt_loader=prompt_loader,
            supervisor=self._supervisors.supervisor,
            tool_hints=tool_hints,
        )
        controllers = ControllerRegistry.build(
            session=bootstrap.session,
            settings=bootstrap.settings,
            hitl_store=bootstrap.hitl_store,
            pending_store=bootstrap.pending_store,
            session_prefs=bootstrap.session_prefs,
            user_config_store=bootstrap.user_config_store,
            hitl_tracer=bootstrap.hitl_tracer,
            message_queue=bootstrap.message_queue,
            supervisor=self._supervisors.supervisor,
            gate=self._gate,
            journal=bootstrap.journal,
        )
        self._adopt(
            bootstrap.session,
            bootstrap.settings,
            controllers,
            bootstrap.message_queue,
            bootstrap.workflow_store,
        )

    @classmethod
    def from_parts(
        cls,
        *,
        session: Session,
        settings: Settings,
        controllers: Controllers,
        message_queue: DurableMessageQueue | None,
        supervisors: SupervisorLocator,
        gate: RunGate,
    ) -> BackendServer:
        """Assemble a server from collaborators that are already built.

        The only alternate constructor: it skips :class:`BackendBootstrap`
        (tests supply their own session and stores) and goes through the
        same :meth:`_adopt` as :meth:`__init__`.

        ``supervisors`` is required, and it is the same handle
        :meth:`__init__` takes: the caller that built the controllers
        passes the locator it built them with. A default would let the
        server talk to one supervisor and its controllers to another —
        the watcher panel would then read a registry nothing writes to.
        ``gate`` is required for the same reason: it is the gate the
        controllers were built with, and the one the server answers with.
        """
        server = cls.__new__(cls)
        server._supervisors = supervisors
        server._gate = gate
        server._adopt(session, settings, controllers, message_queue)
        return server

    def _adopt(
        self,
        session: Session,
        settings: Settings,
        controllers: Controllers,
        message_queue: DurableMessageQueue | None,
        workflow_store: WorkflowStore | None = None,
    ) -> None:
        self._session = session
        self._settings = settings
        self.controllers = controllers
        #: Messages typed during a run, durable — the runtime's queue.
        self.message_queue = message_queue
        self._runtime: SessionRuntime | None = None
        #: Where the project's durable workflow runs are kept; ``None`` on a server from parts.
        self.workflow_store = workflow_store
        self._database = SessionDatabase()
        self._plan_by_mode = PlanApprovalByMode(session, message_queue)
        # The slash-command router, built once. It holds the session
        # and two dispatchers, and neither carries state between
        # commands: the markdown tier discovers its commands per call,
        # so a file dropped into the folder mid-session is still
        # found.
        self._commands = CommandHandler(session)
        # The folder's trust, read afresh: the controller decides per
        # call, so building it once does not freeze the answer.
        self._workspace_trust = WorkspaceTrustController(session.project_dir)
        # A new dialogue should pick up an admin's change.
        session.on_new_dialogue = controllers.group_policy.revalidate_for_new_dialogue
        session.on_agentic_step = controllers.group_policy.revalidate_for_step
        # Leaving a chat ends a turn paused there, as a new message would.
        session.on_leave_dialogue = controllers.runs.end_paused_turn

    # ── Runtime + session identity ────────────────────────────────

    def attach_runtime(self, runtime: SessionRuntime) -> None:
        """Called by :class:`SessionRuntimeFactory` once the runtime
        that owns this backend is built."""
        self._runtime = runtime
        self.controllers.runs.stream_to(runtime.transport.send)
        # A question asked in Auto with no window connected waits only as long as the default bound.
        self._session.sub_agent_hitl.attend_by(lambda: self._has_windows(runtime.transport))
        # After the windows' own subscription, so a plan the mode approves
        # reaches them submitted before decided.
        self._plan_by_mode.wire()
        # What waited on a person before a restart goes now if the mode allows it.
        self._session.mode.release_allowed()

    @staticmethod
    def _has_windows(transport: object) -> bool:
        """Whether a window is connected to answer; a transport that cannot say counts as one."""
        count = getattr(transport, "client_count", None)
        return not isinstance(count, int) or count > 0

    @property
    def runtime(self) -> SessionRuntime | None:
        return self._runtime

    @property
    def project_dir(self) -> Path:
        return self._session.project_dir

    @property
    def mcp_manager(self) -> MCPClientManager:
        """The session's MCP client manager, for the extension installer
        and health monitor."""
        return self._session.mcp_manager

    @property
    def session_id(self) -> str:
        return self._session.session_id

    @property
    def session(self) -> Session:
        return self._session

    @property
    def settings(self) -> Settings:
        return self._settings

    @property
    def gate(self) -> RunGate:
        """Whether this process may run agent sessions.

        The composition root builds one gate per backend process, closes
        it when the group's policy could not be had, and hands it to
        every part that starts an agent run.
        """
        return self._gate

    @property
    def supervisors(self) -> SupervisorLocator:
        """The handle on the supervisor this backend process shares.

        The composition root builds one per backend process and hands
        it to every object that outlives a single session — the server
        and the pool wiring. A caller that assembles a server from
        parts it built itself passes the same locator back to
        :meth:`from_parts`.
        """
        return self._supervisors

    @property
    def supervisor(self) -> ProcessSupervisor:
        """The supervisor this backend process shares."""
        return self._supervisors.supervisor

    @property
    def run_timeout(self) -> int:
        return self._settings.models.max_run_timeout

    @property
    def processing(self) -> bool:
        return self.controllers.runs.is_processing()

    @property
    def turn_in_progress(self) -> bool:
        """A streamed turn is working, so a new message is queued for it."""
        return self.controllers.runs.turn_in_progress

    def activity(self) -> SessionActivity:
        """Running, waiting on a person, or idle (``backend/activity.py``)."""
        waiting = sum(len(m.requirements) for m in self.controllers.hitl.waiting_messages())
        return SessionActivity.of(
            self.session_id,
            run_in_progress=self.processing,
            waiting_approvals=waiting,
            blocked_spawns=self._session.sub_agent_hitl.waiting_count,
            active_subagent_runs=self.controllers.team_wiring.active_subagent_runs(),
        )

    # ── Lifecycle ─────────────────────────────────────────────────

    async def startup(self) -> None:
        await self.controllers.lifecycle.startup()

    async def shutdown(self) -> None:
        # A session shut down follows no policy: a publish must not release its approvals.
        ApprovalsInEffect.unwatch(self._session.live_policy)
        await self.controllers.lifecycle.shutdown()

    async def close_database(self, writing: Iterable[asyncio.Task[Any]] = ()) -> bool:
        """Close the session's Agno database once ``writing`` and its saves are done."""
        return await self._database.close(
            self._session.db,
            session_id=self.session_id,
            run_going=self.processing,
            writing=writing,
        )

    def start_boot_background_services(self) -> None:
        self._session.startup.start_marketplace_refresh_background()

    def register_broadcast(self, subscriber: BroadcastSink) -> None:
        self._session.broadcast_bus.register(subscriber)

    def reload_agents(self) -> bool:
        """Rebuild this session's agents; ``False`` keeps the working ones."""
        return self._session.reload_group_agents()

    async def fire_session_start_hook(self) -> None:
        """Revalidate the group pack, then fire the session's start hook.

        Before the hook so the hook and the first turn see the same
        configuration. A failed revalidation leaves the cached pack in
        place: a session that will not start is worse than one running a
        slightly stale pack. The failure comes back in the result — the
        pack is stale, not the session broken — so it is read here, not
        caught.
        """
        outcome = await self.controllers.group_policy.revalidate_for_new_dialogue()
        if outcome.error:
            logger.warning(
                "group-policy revalidation failed; continuing with the cached pack: %s",
                outcome.error,
            )
        await self._session.fire_session_start_hook()

    # ── Runs ──────────────────────────────────────────────────────

    async def run_message(
        self, text: str, media: MediaAttachments | None = None
    ) -> AsyncIterator[msg.Message]:
        async for proto in self.controllers.runs.run_message(text, media):
            yield proto

    async def cancel_run(self) -> bool:
        return await self.controllers.runs.cancel_run()

    def consume_plan_research_flag(self) -> bool:
        return self._session.plan.consume_research_flag()

    async def resolve_hitl_batch(
        self, decisions: list[msg.HITLDecision]
    ) -> AsyncIterator[msg.Message]:
        resumed = self.controllers.hitl.resolve_batch(decisions)
        async for proto in self.controllers.runs.continue_run(resumed):
            yield proto

    def check_hitl_answers(self, decisions: list[msg.HITLDecision]) -> HitlAnswerCheck:
        """Refusals of the decisions' edits, or how each request is announced as answered."""
        return self.controllers.hitl.check_answers(decisions)

    async def resolve_hitl(
        self, requirement_id: str, action: str, choice: str = "once"
    ) -> AsyncIterator[msg.Message]:
        resumed = self.controllers.hitl.resolve_single(requirement_id, action, choice)
        async for proto in self.controllers.runs.continue_run(resumed):
            yield proto

    async def handle_command(self, text: str) -> msg.CommandResult:
        return await self._commands.handle(text)

    def wire_queue_hook(self, queue: MutableSequence[str]) -> None:
        self.controllers.team_wiring.wire_queue_hook(queue)

    def wire_orchestrate_progress(self, callback: OnProgress) -> None:
        self.controllers.team_wiring.wire_orchestrate_progress(callback)

    # ── Sessions + history ────────────────────────────────────────

    async def list_sessions(self) -> msg.SessionListResult:
        return await self.controllers.sessions.list_sessions()

    async def maybe_auto_name_session(self, session_id: str = "") -> AutoNameResult:
        """A run in progress has the model: the session is titled
        without it rather than queueing a call behind the person's work.
        ``session_id`` is the chat whose run ended; empty is the current one."""
        return await self.controllers.sessions.maybe_auto_name_session(
            model_busy=self.processing, session_id=session_id
        )

    async def title_session(self, name: str) -> PersistResult:
        return await self.controllers.sessions.title(name)

    async def switch_session(self, session_id: str) -> msg.Info:
        return await self.controllers.sessions.switch_session(session_id)

    async def search_chat(
        self, session_id: str, query: str, limit: int = 50
    ) -> list[ChatSearchHit]:
        return await self.controllers.sessions.search_chat(session_id, query, limit)

    async def search_all_chats(self, query: str, limit: int = 50) -> list[GlobalChatSearchHit]:
        return await self.controllers.sessions.search_all_chats(query, limit)

    async def get_chat_history(self, session_id: str) -> list[ChatTurn]:
        return await self.controllers.chat_history.rebuild(session_id)

    async def record_event(self, event: SessionEventDraft) -> SessionEventAppendResult:
        """Keep an event in the session's log, which a reload replays.

        Returns what the append did — a failed write is reported,
        not swallowed.
        """
        return await self._session.append_event(event)

    def session_events(self, event_type: SessionEventKind) -> list[SessionEvent]:
        """The session's logged events of one kind, oldest first."""
        return [e for e in self._session.event_log if e.type == event_type]

    # ── Context ───────────────────────────────────────────────────

    def get_status(self) -> msg.StatusUpdate:
        return self.controllers.context.get_status()

    async def count_context_tokens(self) -> int:
        return await self.controllers.context.count_context_tokens()

    async def context_breakdown(self) -> ContextBreakdown:
        return await self.controllers.context.context_breakdown()

    async def get_pending_messages(self, session_id: str) -> list[PendingMessage]:
        return await self.controllers.context.get_pending_messages(session_id)

    async def get_interrupted_runs(self, session_id: str) -> list[InterruptedRun]:
        return await self.controllers.context.get_interrupted_runs(session_id)

    async def truncate_history(self, session_id: str, run_id: str) -> TruncateHistoryResult:
        return await self.controllers.context.truncate_history(session_id, run_id)

    async def switch_model(self, model_name: str) -> msg.Info | msg.Error:
        return await self.controllers.model_switcher.switch_once_listed(model_name)

    def toggle_verbose(self) -> bool:
        return self._settings.display.toggle_show_routing()

    # ── MCP ───────────────────────────────────────────────────────

    async def toggle_mcp(self, server_name: str, connect: bool) -> msg.Info | msg.Error:
        return await self.controllers.mcp.toggle(server_name, connect)

    def get_mcp_status(self) -> list[McpServerStatus]:
        return self.controllers.mcp.status()

    async def get_mcp_server_details(self) -> list[MCPServerSnapshot]:
        return await self.controllers.mcp.server_details()

    def get_mcp_servers(self) -> list[MCPServerSummary]:
        return self.controllers.mcp.servers()

    async def mcp_connect(self, server_name: str) -> msg.Info:
        return await self.controllers.mcp.connect(server_name)

    # ── /loop + scheduler ─────────────────────────────────────────

    async def loop_pause(self) -> bool:
        return await self.controllers.loop.pause()

    async def loop_status(self) -> LoopStatusSnapshot:
        return await self.controllers.loop.status()

    async def get_scheduled_tasks(self, include_done: bool = True) -> list[ScheduledTask]:
        return await self.controllers.loop.scheduler.list_all(include_done)

    # ── Files, plan, todos, visualization, processes ──────────────

    def read_file(self, path: str) -> ReadFileResult:
        return self.controllers.files.read_file(path)

    def read_file_bytes(self, path: str) -> ReadFileBytesResult:
        return self.controllers.files.read_file_bytes(path)

    def get_latest_plan(self) -> LatestPlanResult:
        return self.controllers.plan_snapshots.latest()

    def get_todos(self) -> list[TodoItemWire]:
        return self.controllers.plan_snapshots.todos()

    def dispatch_visualization_action(
        self, entry: VisualizationAction
    ) -> VisualizationActionResult:
        return self.controllers.viz_actions.dispatch(entry)

    def report_visualization_verdict(
        self, verdict: VisualizationVerdict
    ) -> VisualizationVerdictResult:
        """Record what the client drew of a card, for the visualizer's recap.

        The verdict is kept against the card's spec id and revision — a
        card drawn twice has two verdicts, and a late one cannot answer
        for the other draw — and the visualizer's recap quotes it, so
        the agent is told what is on the screen.
        """
        VERDICTS.report(verdict)
        return VisualizationVerdictResult.of(verdict)

    def list_background_processes(self) -> list[ProcessRow]:
        return self.controllers.processes.list()

    # ── Workspace trust ───────────────────────────────────────────

    @property
    def workspace_trust(self) -> WorkspaceTrustController:
        """Status and answers for this runtime's folder, read afresh."""
        return self._workspace_trust

    async def apply_workspace_trust(self) -> None:
        """Rebuild this runtime's session after the folder's trust changed:
        settings reload with or without the folder's config, then everything
        the folder contributes (:meth:`Session.apply_workspace_trust`)."""
        settings = reload_settings(self.project_dir)
        self._settings = settings
        await self._session.apply_workspace_trust(settings)
        self.controllers.context.use_settings(settings)

    # ── Panels + plugins ──────────────────────────────────────────

    @property
    def skill_names(self) -> list[str]:
        return self.controllers.panels.skill_names()

    def get_skill_pool(self) -> SkillPool:
        return self.controllers.panels.skill_pool()

    def get_agent_details(self) -> list[AgentInfo]:
        return self.controllers.panels.agent_details()

    def promote_ephemeral_agent(self, name: str, target: str = "project") -> PromoteEphemeralResult:
        return self.controllers.panels.promote_ephemeral_agent(name, target)

    def get_hooks_details(self) -> list[HookEntryView]:
        return self.controllers.panels.hooks_details()

    def get_skill_details(self) -> list[SkillInfo]:
        return self.controllers.panels.skill_details()

    def get_output_styles(self) -> OutputStylesResult:
        return self.controllers.panels.output_styles()

    def get_group_policy(self) -> GroupPolicyPackResult:
        return self.controllers.panels.group_policy()

    def get_slash_commands(self) -> list[SlashCommandEntry]:
        return self.controllers.panels.slash_commands()

    def get_plugin_details(self) -> list[PluginInfo]:
        return self.controllers.plugins.list_installed()

    def get_marketplaces(self) -> list[MarketplaceInfo]:
        return self.controllers.marketplaces.list_registered()
