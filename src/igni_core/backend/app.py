"""Composition root for the backend process.

:class:`BackendApp` runs the boot in order: listen, load settings, build the
session and its collaborators, print the ready line, then hand everything to
:class:`~igni_core.backend.serving_backend.ServingBackend`, which serves and
owns the teardown order.
"""

from __future__ import annotations

import asyncio
import logging
import os

from igni_core.backend.agent_refresh import AgentRefresh
from igni_core.backend.ask_expiry import AskExpiry
from igni_core.backend.backend_notifications import BackendNotifications
from igni_core.backend.docchain_approvals import (
    DocChainApprovals,
    docchain_access,
    signed_in_org,
    signed_in_person,
    signed_in_space,
    signed_in_space_id,
)
from igni_core.backend.extension_startup import ExtensionStartup, ExtensionStartupContext
from igni_core.backend.extensions_runtime import ExtensionsRuntime
from igni_core.backend.host_model_runtime import HostModelRuntime
from igni_core.backend.igni_server_access import IgniServerAccess
from igni_core.backend.login_coordinator import LoginCoordinator
from igni_core.backend.observed_transport import ObservedTransport
from igni_core.backend.pool_rpcs import ApproverTokenRpc, TerminalRpc, WorkspaceAccessRpc
from igni_core.backend.pool_scheduled_runs import PoolScheduledRuns
from igni_core.backend.pool_wiring import PoolWiring
from igni_core.backend.process_environment import ProcessEnvironment
from igni_core.backend.push_bridge import PushNotificationBridge
from igni_core.backend.rpc_router import RpcRouter
from igni_core.backend.schemas_lifecycle import BackendLaunch
from igni_core.backend.schemas_pool import ProjectDirs
from igni_core.backend.schemas_rpc import LifecyclePhase
from igni_core.backend.server import BackendServer
from igni_core.backend.service_event_ingress import ServiceEventIngress
from igni_core.backend.serving_backend import BackendParts, ServingBackend
from igni_core.backend.session_orchestrator import SessionOrchestrator
from igni_core.backend.session_runtime_factory import BootRuntime
from igni_core.backend.settings_loader import BackendSettingsLoader
from igni_core.backend.supervisor import BackendSupervisor
from igni_core.backend.terminal.terminal_registry import TerminalRegistry
from igni_core.backend.transport_builder import TransportBuilder
from igni_core.backend.workflow_keeper import WorkflowKeeper
from igni_core.backend.workspace_access_watch import WorkspaceAccessWatch
from igni_core.core.approvals.docchain.ask_spaces import IgniServerAskSpaces
from igni_core.core.approvals.docchain.device_signatures import IgniServerDeviceKeys
from igni_core.core.approvals.journal import ApprovalJournal
from igni_core.core.config.group_policy.gate import RunGate
from igni_core.core.config.settings import Settings
from igni_core.core.db.locator import StorageLocator
from igni_core.core.layer import BackendHooks, layers
from igni_core.core.mcp.hints import ToolHintsRegistry
from igni_core.core.observability import OtelRuntime
from igni_core.core.plugins.installer import PluginInstaller
from igni_core.core.prompts.contributions import PromptContributions
from igni_core.core.prompts.fragments import PromptFragments
from igni_core.core.prompts.loader import PromptLoader
from igni_core.core.sentiment.judge import SentimentJudge
from igni_core.core.session.session_reads import SessionReadStore
from igni_core.core.tools.process_supervisor_locator import SupervisorLocator
from igni_core.core.utils.audit import AuditLogger
from igni_core.core.workflows.store import WorkflowStore
from igni_core.extensions.principal import SignedInPerson
from igni_core.extensions.store import ExtensionStore

logger = logging.getLogger(__name__)


class BackendApp:
    """The backend's composition root: boots, serves, and tears down.

    :attr:`transport` and :attr:`supervisor` stay ``None`` until the boot
    reaches them; they are what a caller watching the boot polls.
    """

    def __init__(self, launch: BackendLaunch) -> None:
        self._launch = launch
        # Cached: the layer builds new hooks on every ask (``core/layer.py``).
        self._guest = layers.current().backend()
        self._transport_builder = TransportBuilder(
            socket_path=launch.socket_path, ws_port=launch.ws_port, ws_token=launch.ws_token
        )
        self._transport: ObservedTransport | None = None
        self._supervisor: BackendSupervisor | None = None

    @property
    def guest(self) -> BackendHooks:
        """What the deployment layer does around boot and serving."""
        return self._guest

    @property
    def transport(self) -> ObservedTransport | None:
        return self._transport

    @property
    def supervisor(self) -> BackendSupervisor | None:
        return self._supervisor

    @property
    def serving_port(self) -> int | None:
        """The WebSocket port, once the backend serves; ``None`` before and after."""
        ws = self._transport_builder.ws_transport
        supervisor = self._supervisor
        if ws is None or supervisor is None or supervisor.phase is not LifecyclePhase.RUNNING:
            return None
        return ws.port

    def request_shutdown(self) -> None:
        if self._supervisor is not None:
            self._supervisor.request_shutdown()

    async def run(self) -> None:
        """Boot, serve, and tear down. Exceptions in the boot or
        serve phases are logged; teardown always runs."""
        try:
            await self._boot_and_serve()
        finally:
            # Whatever ended the process, the layer tidies what it keeps
            # (the cloud's: ``ready`` and the activity file).
            await self._guest.stop()
            # And what traces are held go to the collector before it ends.
            OtelRuntime.stop()

    async def _boot_and_serve(self) -> None:
        transport = await self._listen()
        # Whether this process may run agent sessions. Built here, at the
        # composition root, so the settings loader that closes it and the
        # controllers that read it share one gate.
        gate = RunGate()
        settings = BackendSettingsLoader(
            self._launch.project_dir, gate, self._launch.cli_overrides
        ).load()
        store = ExtensionStore()
        ProcessEnvironment.enter(
            settings,
            tenant=self._guest.tenant,
            person=SignedInPerson(settings.auth.credentials_file, store),
        )
        parts = await self._assemble(transport, settings, store, gate)
        await ServingBackend(parts).serve()

    async def _listen(self) -> ObservedTransport:
        guest = self._guest
        guest.starting()
        # Wrapped once, at the root, so the host object model sees every
        # message igni sends any window (``observed_transport``).
        transport = ObservedTransport(await self._transport_builder.build())
        self._transport = transport
        # Listening, imports done. A layer may wait here for what it needs
        # before igni opens any state (the cloud's: a producer to bind to).
        await guest.listening(transport)
        if await guest.bind(transport):
            # Something was mounted since: a working directory taken
            # before it would still be the old one.
            os.chdir(self._launch.project_dir)
        return transport

    async def _assemble(
        self,
        transport: ObservedTransport,
        settings: Settings,
        store: ExtensionStore,
        gate: RunGate,
    ) -> BackendParts:
        launch = self._launch
        builder = self._transport_builder
        # What extensions have done to the prompts. One table for the
        # process: the extension system registers into it and every
        # session of this backend reads from it.
        contributions = PromptContributions()
        # The anchors extensions fill into the prompts. One table for the
        # process: the extension system registers into it and every
        # session of this backend reads from it.
        prompt_loader = PromptLoader(PromptFragments())
        # What the extension tools say about themselves. One table for
        # the process: the extension installer declares into it and
        # every session of this backend judges those tools by it.
        tool_hints = ToolHintsRegistry.shared()
        # The supervisor this backend process shares — one registry,
        # one watcher panel, one foreground slot, whatever the number
        # of windows. Built here, at the composition root, and handed
        # to everything that outlives a single session.
        supervisors = SupervisorLocator()
        backend = BackendServer(
            settings,
            project_dir=launch.project_dir,
            resume_session_id=launch.resume_session_id,
            additional_dirs=launch.additional_dirs,
            contributions=contributions,
            prompt_loader=prompt_loader,
            supervisors=supervisors,
            gate=gate,
            tool_hints=tool_hints,
        )
        # Hydrates any persisted ``/loop`` state from the project's ``state.db``.
        await backend.startup()
        loop = asyncio.get_running_loop()
        supervisor = BackendSupervisor.started(
            transport=transport, loop=loop, project_dir=launch.project_dir, backend=backend
        )
        self._supervisor = supervisor
        push_bridge = PushNotificationBridge.wired(transport=transport, loop=loop, backend=backend)
        login = LoginCoordinator(backend=backend, push_bridge=push_bridge)
        plugins_dir = PluginInstaller(data_dir=settings.storage.data_dir).plugins_dir
        extensions = ExtensionsRuntime.build(
            mcp=backend.mcp_manager,
            plugins_dir=plugins_dir,
            store=store,
            prompts=contributions,
            prompt_loader=prompt_loader,
        )
        # Read per call: signing in can change which server it is.
        access = IgniServerAccess(
            credentials_file=settings.auth.credentials_file,
            api_url=lambda: backend.settings.api_url,
        )
        notifications = BackendNotifications.build(
            settings=settings,
            access=access,
            push_bridge=push_bridge,
            runtime=extensions,
            mcp=backend.mcp_manager,
            login=login,
            on_policy=backend.controllers.group_policy.refresh_now,
        )
        extensions.attach_faults(notifications.center)
        # Where igni's port serves the pages' files (the cloud), from the
        # origins the extension runtime starts.
        if builder.page_files is not None:
            builder.page_files.bind(extensions.origins)
        router = RpcRouter(
            backend=backend,
            login=login,
            push=push_bridge,
            extensions=extensions.rpc,
            origins=extensions.origins,
            extension_store=store,
            notifications=notifications.center,
        )
        rpc_table = router.build_table()

        # A second client opening the same project finds this backend here.
        if ws := builder.ws_transport:
            supervisor.write_discovery_lockfile(ws.port, ws_token=builder.program_token)
        # Before background services: the shell gates on this line, and
        # knowledge load is GIL-heavy enough to look like a hang.
        builder.ready_line().emit()
        backend.start_boot_background_services()

        orchestrator = SessionOrchestrator.start(
            boot=BootRuntime(
                backend=backend, rpc_table=rpc_table, router=router, queue=backend.message_queue
            ),
            wiring=PoolWiring(
                transport=transport,
                push_bridge=push_bridge,
                login=login,
                supervisors=supervisors,
                gate=gate,
                contributions=contributions,
                prompt_loader=prompt_loader,
                tool_hints=tool_hints,
                extensions=extensions.rpc,
                origins=extensions.origins,
                extension_store=store,
                notifications=notifications.center,
                extension_mcp=backend.mcp_manager,
                sentiment=SentimentJudge(),
            ),
            settings=settings,
            dirs=ProjectDirs(
                project_dir=launch.project_dir, additional_dirs=launch.additional_dirs
            ),
            cli_overrides=launch.cli_overrides,
        )
        # A sign-in or a server choice made through one session reaches
        # every session of the pool, models and all, without a restart.
        login.on_server_chosen(orchestrator.follow_server)

        def follow_sign_in() -> None:
            orchestrator.follow_sign_in(backend.settings.api_url, backend.settings.portal_url or "")

        login.on_signed_in(follow_sign_in)
        # When what extensions do to the prompts changes, every session's
        # agent is rebuilt, once, on the next turn of the loop.
        contributions.watch(AgentRefresh(loop=loop, refresh=orchestrator.refresh_agents).request)
        # The WebSocket's guard mints the tokens igni's window hands a
        # program it lets answer approval requests.
        orchestrator.mount(ApproverTokenRpc(builder.ws_transport))
        # Each chat's terminals: each opens in the folder of the chat it
        # was opened for, runs on while its windows look elsewhere or
        # reconnect, and ends when closed, when its chat is deleted, or
        # when igni stops; the organisation's policy may turn them off,
        # read at every open, and a VM's profile, which also ends the open ones.
        terminals = TerminalRegistry(
            send=transport.send, cwd=launch.project_dir, audit=AuditLogger(settings)
        )
        orchestrator.mount(
            TerminalRpc(
                terminals,
                policy=lambda: backend.settings.permissions.mode_policy,
                folder=orchestrator.dir_for,
            )
        )
        orchestrator.mount(
            WorkspaceAccessRpc(
                WorkspaceAccessWatch(loop=loop, terminals=terminals, send=transport.send)
            )
        )
        transport.watch_connections(terminals.connection_watcher)
        pool = orchestrator.pool
        pool.watch_deletions(terminals.session_deleted)
        supervisor.set_pool(pool)
        # Each scheduled run in a session of the pool of its own. Idempotent;
        # the window can retry with the ``start_scheduler`` RPC.
        push_bridge.bind_scheduled_runs(PoolScheduledRuns.factory(orchestrator))
        try:
            push_bridge.start_scheduler(backend)
        except Exception:
            logger.exception("Auto-start of scheduler failed; will retry on client RPC")
        host = HostModelRuntime.build(
            orchestrator=orchestrator,
            transport=transport,
            runtime=extensions,
            project_dir=launch.project_dir,
            store=store,
            notices=notifications.notices,
            reads=SessionReadStore.from_locator(StorageLocator.from_settings(settings)),
        )
        producer_db = StorageLocator.from_settings(settings).project_database(launch.project_dir)
        ingress = ServiceEventIngress.build(
            producer_db=producer_db,
            signed_in=access.signed_in_server(),
            orchestrator=orchestrator,
            hooks=extensions.hooks,
            fetches_own_events=layers.current().fetches_own_events(),
            docchain=DocChainApprovals(
                db=producer_db,
                access=docchain_access(access.token_exchange(), extensions.origins),
                orchestrator=orchestrator,
                person=signed_in_person(settings.auth.credentials_file),
                keys=IgniServerDeviceKeys(access.signed_in_server()),
                org=signed_in_org(settings.auth.credentials_file),
                space=signed_in_space(settings.auth.credentials_file),
                # A decision on an ask from a further space wakes the space (SRV-6).
                ask_spaces=IgniServerAskSpaces(
                    access.signed_in_server(), signed_in_space_id(settings.auth.credentials_file)
                ),
            ),
            # A person's asks are declined once they expire (CORE-7).
            expiry=AskExpiry(journal=ApprovalJournal(producer_db), orchestrator=orchestrator),
            # Durable workflow runs igni stopped under go on.
            workflows=WorkflowKeeper(store=WorkflowStore(producer_db), orchestrator=orchestrator),
        )
        orchestrator.mount(ingress.rpc())
        # Background-process narration goes to the boot session only while
        # it is the only one.
        push_bridge.set_live_session_count(lambda: len(pool.runtimes))
        supervisor.start_evictor()
        supervisor.mark_running()
        # Before any window connects: an idle process nobody is looking at
        # is the one a layer that suspends most wants to know about.
        self._guest.serving(
            model=host.model,
            transport=transport,
            orchestrator=orchestrator,
            notifications=notifications.center,
            on_rebind=supervisor.request_shutdown,
            api_url=access.api_url,
            on_signed_in=login.notify_signed_in,
            # A token the layer renews reaches every session the same way.
            on_token_renewed=follow_sign_in,
        )
        startup = ExtensionStartup(
            runtime=extensions,
            context=ExtensionStartupContext(
                settings=settings,
                project_dir=launch.project_dir,
                plugins_dir=plugins_dir,
                store=store,
                access=access,
                mcp=backend.mcp_manager,
                login=login,
                orchestrator=orchestrator,
                host_channel=host.channel,
            ),
        )
        return BackendParts(
            supervisor=supervisor,
            orchestrator=orchestrator,
            transport=transport,
            no_timeout=launch.ws_port is not None,
            notifications=notifications,
            ingress=ingress,
            extensions=extensions,
            startup=startup,
            host=host,
            terminals=terminals,
        )
