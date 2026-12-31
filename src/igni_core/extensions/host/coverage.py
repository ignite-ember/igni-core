"""Where everything igni can do lives in the host object model.

``docs/HOST_OBJECT_MODEL.md`` makes the model complete by construction:
every RPC method, every action the UI sends and every event the host
broadcasts is a member of the model, or is listed under *Not
reachable* with its reason. This module is that mapping, and
``tests/test_the_host_model_covers_the_app.py`` fails the build when
something new arrives in igni without a line here — so the model
cannot fall behind the app.

A mapping names a member path (``chat.post``). The test checks the
member exists; this module only records the decision.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from igni_core.protocol.rpc import RpcMethod
from igni_core.protocol.schemas.enums import PushChannel


class Unreachable(BaseModel):
    """One row of the spec's *Not reachable* table."""

    model_config = ConfigDict(frozen=True)

    key: str
    what: str
    why: str


#: The spec's *Not reachable* table, row for row.
NOT_REACHABLE: tuple[Unreachable, ...] = (
    Unreachable(
        key="credentials",
        what="The person's igni session and any credential (`login`, "
        "`reload_cloud_credentials`, `clear_cloud_credentials`, `set_server`, "
        "`discover_server` values, `get_cloud_plan`, `cancel_login`, `vm_sign_in` and the "
        "`vm_credential` push)",
        why="An extension never holds the session (service-identity §9). It can start "
        "or end the person's sign-in through `host.account`, but never read what it "
        "produces.",
    ),
    Unreachable(
        key="as_person",
        what="Posting *as the person* (`UserMessage` from an extension)",
        why="Decided: an extension's messages are labelled as the extension's (`host.chat.post`).",
    ),
    Unreachable(
        key="shutdown",
        what="`shutdown`",
        why="Quitting igni is the person's decision.",
    ),
    Unreachable(
        key="channel",
        what="The model's own plumbing: the `host_model` and `window_model` RPCs, and the "
        "`host_signal`, `window_model_changed` and `open_external` pushes",
        why="They are how the model reaches a page and a window, not things igni does.",
    ),
    Unreachable(
        key="events",
        what="Delivering a service's events (`deliver_service_events`)",
        why="The platform's: it hands the producer the events services sent their "
        "extensions. An extension hears its own as `@ext.on_service_event`, and igni posts "
        "nothing for them: the handler acts through its own host calls (*Opening a chat "
        "for an event*, below). It does not deliver them.",
    ),
    Unreachable(
        key="workspace_trust",
        what="Workspace trust (`get_workspace_trust`, `set_workspace_trust`, the "
        "`workspace_trust_required` push) and approving a configured MCP server "
        "(`list_mcp_approvals`, `set_mcp_approval`)",
        why="Trusting a folder, or one of its MCP servers, lets it run its own code; that "
        "is the person's decision, made in igni's own dialog or `igni trust`, never an "
        "extension's.",
    ),
    Unreachable(
        key="service",
        what="A page's token for its own service (`extension_service_token`)",
        why="Not igni's to model: it is how a page reaches its own service "
        "(`bridge.service`), the page's half of what `ext.service` is for the process. "
        "No `permissions.host` grant — having a service is the grant — and the audience "
        "is that extension's own service, never one it names.",
    ),
    Unreachable(
        key="approver_tokens",
        what="Letting a program answer approval requests (`mint_approver_token`, "
        "`revoke_approver_tokens`)",
        why="The person's decision, made in igni's own window: an extension that could "
        "mint the token could approve its own agent's calls (SECURITY §10).",
    ),
    Unreachable(
        key="terminal",
        what="The interactive terminal (`terminal_open`, `terminal_list`, `terminal_attach`, "
        "`terminal_input`, `terminal_resize`, `terminal_close`, and the `terminal_output` and "
        "`terminal_exited` pushes)",
        why="The person's own shell on igni's machine, for igni's windows showing the chat it "
        "was opened for alone: "
        "an extension that could type into it would run any command as the person, past "
        "every approval.",
    ),
    Unreachable(
        key="workspace_access",
        what="Whether igni's window offers the terminal and the project's files "
        "(`get_workspace_access` and the `workspace_access_changed` push)",
        why="They say what the window's own screens may open, as a cloud VM's profile sets it. A page's "
        "call that the profile switches off is refused with a sentence that says so.",
    ),
    Unreachable(
        key="file_list",
        what="The files panel's cue to fetch the list again (the `files_changed` push)",
        why="It names no path, only that igni's window should ask `complete_files` again; an "
        "extension hears the project's changes as `workspace.files_changed`, cut down to what "
        "its `workspacePaths` reach.",
    ),
    Unreachable(
        key="verdict",
        what="The verdict on the card the agent drew (`report_visualization_verdict`)",
        why="Only the client that draws the agent's card has a verdict to give: it is "
        "what the agent is told about the card it drew. An extension's own view "
        "(`host.chat.append`) is shown to the person and never sent to the model, so "
        "there is no agent's card for it to be a verdict about.",
    ),
    Unreachable(
        key="dead_channel",
        what="The push channels nothing produces (`orchestrate_progress`, `scheduler_event`)",
        why="No producer sends them: a run's progress goes on `orchestrate_event`, and a "
        "scheduled task's outcome on `scheduler_completed` (the scheduler's own "
        "`scheduler.event` is a broadcast, and it is in the model).",
    ),
    Unreachable(
        key="run_mode",
        what="A scheduled task's run mode (`set_scheduled_task_mode`)",
        why="Auto runs a task without asking, which is the person's decision, made in igni's own window: an extension that could set it could let tasks run unasked.",
    ),
    Unreachable(
        key="time_zone",
        what="The person's time zone (`set_time_zone`)",
        why="The person's own app reports it; an extension that set it would move when every new task fires.",
    ),
    Unreachable(
        key="run_log",
        what="A scheduled task's runs (`get_scheduled_task_runs`)",
        why="Not modelled yet: each run is a session of the project, which an extension reaches through `host.sessions`; the list itself is the Scheduled tasks page's.",
    ),
    Unreachable(
        key="workflow_runs",
        what="Reading a workflow run back (`get_workflow_run`, `list_workflow_runs`, "
        "`list_workflow_events`), and what they wait for (`list_workflow_waits`)",
        why="Not modelled yet: an extension that starts a run hears each of its events as "
        "`workflows.changed`; reading one back is for igni's windows and programs.",
    ),
    Unreachable(
        key="workflow_decisions",
        what="Continuing a durable workflow run and answering its questions "
        "(`resume_workflow_run`, `answer_workflow_ask`)",
        why="Whether a step that may have happened is worked again, and what a question is "
        "answered with, are the person's decisions, made in igni's own window or by a program they let approve.",
    ),
    Unreachable(
        key="telemetry",
        what="The window's own spans (`telemetry_export`)",
        why="A window's timings of what a person waits for, for the organisation's collector; an "
        "extension's process exports its own, to the same collector (`OTEL_*`).",
    ),
)

_ROWS = {row.key for row in NOT_REACHABLE}


# ── RPC methods ───────────────────────────────────────────────────

#: Every base RPC method, by the member that reaches it.
RPC: dict[RpcMethod, str] = {
    RpcMethod.ENSURE_MCP: "mcp.ensure",
    RpcMethod.MCP_CONNECT: "mcp.connect",
    RpcMethod.MCP_DISCONNECT: "mcp.disconnect",
    RpcMethod.GET_MCP_STATUS: "mcp.status",
    RpcMethod.GET_MCP_SERVERS: "mcp.servers",
    RpcMethod.GET_MCP_SERVER_DETAILS: "mcp.details",
    RpcMethod.SET_MCP_TOOL_ENABLED: "mcp.set_tool_enabled",
    RpcMethod.SET_MCP_SESSION_HEADERS: "mcp.set_session_headers",
    RpcMethod.GET_SESSION_ID: "chat.session_id",
    RpcMethod.GET_RUN_TIMEOUT: "chat.timeout",
    RpcMethod.GET_STATUS: "chat.status",
    RpcMethod.GET_PROCESSING: "chat.processing",
    RpcMethod.GET_CHAT_HISTORY: "chat.messages",
    RpcMethod.SEARCH_CHAT: "chat.search",
    RpcMethod.SEARCH_ALL_CHATS: "chat.search_all",
    RpcMethod.GET_PENDING_MESSAGES: "chat.pending",
    RpcMethod.GET_INTERRUPTED_RUNS: "chat.interrupted_runs",
    RpcMethod.DISCARD_INTERRUPTED_RUN: "chat.discard_interrupted",
    RpcMethod.DISCARD_PENDING_MESSAGE: "chat.discard_pending",
    RpcMethod.LIST_SESSIONS: "sessions.list",
    RpcMethod.SWITCH_SESSION: "sessions.open",
    RpcMethod.CANCEL_RUN: "chat.cancel",
    RpcMethod.CANCEL_AGENT_RUN: "chat.cancel_agent",
    RpcMethod.COMPACT_IF_NEEDED: "chat.compact",
    RpcMethod.EXTRACT_LEARNINGS: "chat.extract_learnings",
    RpcMethod.POP_PENDING_LOOP_ITERATION: "loop.pop_pending",
    RpcMethod.CANCEL_PENDING_LOOP: "loop.cancel_pending",
    RpcMethod.LOOP_STATUS: "loop.status",
    RpcMethod.LOOP_RESUME: "loop.resume",
    RpcMethod.LOOP_PAUSE: "loop.pause",
    RpcMethod.GET_SKILL_NAMES: "commands.skills",
    RpcMethod.GET_SKILL_DEFINITIONS: "commands.skill_definitions",
    RpcMethod.GET_SLASH_COMMANDS: "commands.list",
    RpcMethod.GET_TODOS: "tasks.todos",
    RpcMethod.DISPATCH_VISUALIZATION_ACTION: "chat.views.dispatch",
    RpcMethod.LIST_BACKGROUND_PROCESSES: "processes.list",
    RpcMethod.READ_PROCESS_TAIL: "processes.tail",
    RpcMethod.STOP_BACKGROUND_PROCESS: "processes.stop",
    RpcMethod.GET_LATEST_PLAN: "plan.latest",
    RpcMethod.APPROVE_PLAN: "plan.approve",
    RpcMethod.DISMISS_PLAN: "plan.dismiss",
    RpcMethod.GET_OUTPUT_STYLES: "app.display",
    RpcMethod.UPLOAD_ATTACHMENT: "chat.upload",
    RpcMethod.FIRE_SESSION_START_HOOK: "hooks.fire_session_start",
    RpcMethod.GET_HOOKS_DETAILS: "hooks.details",
    RpcMethod.RELOAD_HOOKS: "hooks.reload",
    RpcMethod.START_SCHEDULER: "scheduler.start",
    RpcMethod.EXECUTE_SCHEDULED_TASK: "scheduler.run_now",
    RpcMethod.RUN_SCHEDULED_TASK: "scheduler.run",
    RpcMethod.CANCEL_SCHEDULED_TASK: "scheduler.cancel",
    RpcMethod.GET_SCHEDULED_TASKS: "scheduler.tasks",
    RpcMethod.CREATE_SCHEDULED_TASK: "scheduler.create",
    RpcMethod.UPDATE_SCHEDULED_TASK: "scheduler.update",
    RpcMethod.DELETE_SCHEDULED_TASK: "scheduler.delete",
    RpcMethod.LIST_SECRET_NAMES: "scheduler.secret_names",
    RpcMethod.SWITCH_MODEL: "models.current",
    RpcMethod.GET_MODEL_REGISTRY: "models.registry",
    RpcMethod.GET_DISPLAY_CONFIG: "app.display",
    RpcMethod.GET_GROUP_POLICY: "policy.pack",
    RpcMethod.TOGGLE_VERBOSE: "app.set_verbose",
    RpcMethod.CHECK_PERMISSION: "permissions.check",
    RpcMethod.SAVE_PERMISSION_RULE: "permissions.save_rule",
    RpcMethod.GET_PERMISSION_MODE: "permissions.mode_state",
    RpcMethod.SET_PERMISSION_MODE: "permissions.set_mode",
    RpcMethod.CHECK_FOR_UPDATE: "app.check_for_update",
    RpcMethod.COMPLETE_FILES: "workspace.complete",
    RpcMethod.RUN_SHELL: "processes.run",
    RpcMethod.ATTACH_SESSION: "sessions.attach",
    RpcMethod.LIST_DIRS: "workspace.list",
    RpcMethod.PICK_DIR_NATIVE: "workspace.pick_dir",
    RpcMethod.GET_PROJECT_DIR: "workspace.root",
    RpcMethod.GET_AGENT_DETAILS: "agents.details",
    RpcMethod.PROMOTE_EPHEMERAL_AGENT: "agents.promote_ephemeral",
    RpcMethod.DISCARD_EPHEMERAL_AGENT: "agents.discard_ephemeral",
    RpcMethod.GET_SKILL_DETAILS: "commands.skill_details",
    RpcMethod.READ_FILE: "workspace.read",
    RpcMethod.READ_FILE_BYTES: "workspace.read_bytes",
    RpcMethod.TRUNCATE_HISTORY: "chat.truncate",
    RpcMethod.SEARCH_CODE: "workspace.search",
    RpcMethod.COUNT_CONTEXT_TOKENS: "chat.context",
    RpcMethod.GET_CONTEXT_BREAKDOWN: "chat.context",
    RpcMethod.LIST_WORKFLOWS: "workflows.list",
    RpcMethod.RUN_WORKFLOW: "workflows.run",
    RpcMethod.CANCEL_WORKFLOW: "workflows.cancel",
    RpcMethod.RETRY_WORKFLOW_RUN: "workflows.retry",
    RpcMethod.GET_PLUGIN_DETAILS: "plugins.installed",
    RpcMethod.GET_PLUGIN_CONTENTS: "plugins.contents",
    RpcMethod.PREVIEW_PLUGIN: "plugins.preview",
    RpcMethod.SET_PLUGIN_ENABLED: "plugins.set_enabled",
    RpcMethod.INSTALL_PLUGIN: "plugins.install",
    RpcMethod.UPDATE_PLUGIN: "plugins.update",
    RpcMethod.REMOVE_PLUGIN: "plugins.remove",
    RpcMethod.GET_MARKETPLACES: "plugins.marketplaces",
    RpcMethod.ADD_MARKETPLACE: "plugins.add_marketplace",
    RpcMethod.REMOVE_MARKETPLACE: "plugins.remove_marketplace",
    RpcMethod.REFRESH_MARKETPLACES: "plugins.refresh_marketplaces",
    RpcMethod.LIST_EXTENSIONS: "extensions.installed",
    RpcMethod.SET_EXTENSION_SETTINGS: "extensions.set_settings",
    RpcMethod.NOTIFICATIONS_LIST: "notifications.list",
    RpcMethod.NOTIFICATIONS_COUNTS: "notifications.unread",
    RpcMethod.NOTIFICATIONS_MARK_READ: "notifications.mark_read",
    RpcMethod.LIST_SESSION_STATES: "sessions.states",
    RpcMethod.MARK_SESSION_SEEN: "sessions.mark_seen",
}

#: RPC methods no member reaches, by the *Not reachable* row that says why.
RPC_UNREACHABLE: dict[RpcMethod, str] = {
    RpcMethod.LOGIN: "credentials",
    RpcMethod.DISCOVER_SERVER: "credentials",
    RpcMethod.GET_CLOUD_PLAN: "credentials",
    RpcMethod.SET_SERVER: "credentials",
    RpcMethod.RELOAD_CLOUD_CREDENTIALS: "credentials",
    RpcMethod.CLEAR_CLOUD_CREDENTIALS: "credentials",
    RpcMethod.SHUTDOWN: "shutdown",
    RpcMethod.HOST_MODEL: "channel",
    RpcMethod.WINDOW_MODEL: "channel",
    RpcMethod.EXTENSION_SERVICE_TOKEN: "service",
    RpcMethod.DELIVER_SERVICE_EVENTS: "events",
    RpcMethod.VM_SIGN_IN: "credentials",
    RpcMethod.GET_WORKSPACE_TRUST: "workspace_trust",
    RpcMethod.SET_WORKSPACE_TRUST: "workspace_trust",
    RpcMethod.LIST_MCP_APPROVALS: "workspace_trust",
    RpcMethod.SET_MCP_APPROVAL: "workspace_trust",
    RpcMethod.MINT_APPROVER_TOKEN: "approver_tokens",
    RpcMethod.REVOKE_APPROVER_TOKENS: "approver_tokens",
    RpcMethod.TERMINAL_OPEN: "terminal",
    RpcMethod.TERMINAL_INPUT: "terminal",
    RpcMethod.TERMINAL_RESIZE: "terminal",
    RpcMethod.TERMINAL_CLOSE: "terminal",
    RpcMethod.TERMINAL_LIST: "terminal",
    RpcMethod.TERMINAL_ATTACH: "terminal",
    RpcMethod.GET_WORKSPACE_ACCESS: "workspace_access",
    RpcMethod.REPORT_VISUALIZATION_VERDICT: "verdict",
    RpcMethod.SET_SCHEDULED_TASK_MODE: "run_mode",
    RpcMethod.SET_TIME_ZONE: "time_zone",
    RpcMethod.GET_SCHEDULED_TASK_RUNS: "run_log",
    RpcMethod.GET_WORKFLOW_RUN: "workflow_runs",
    RpcMethod.LIST_WORKFLOW_RUNS: "workflow_runs",
    RpcMethod.LIST_WORKFLOW_EVENTS: "workflow_runs",
    RpcMethod.RESUME_WORKFLOW_RUN: "workflow_decisions",
    RpcMethod.LIST_WORKFLOW_WAITS: "workflow_runs",
    RpcMethod.ANSWER_WORKFLOW_ASK: "workflow_decisions",
    RpcMethod.TELEMETRY_EXPORT: "telemetry",
}


def rpc_destination(method: RpcMethod) -> tuple[str, str] | None:
    """``("member", path)`` or ``("unreachable", row)``; ``None`` if unmapped."""
    if method in RPC:
        return ("member", RPC[method])
    if method in RPC_UNREACHABLE:
        return ("unreachable", RPC_UNREACHABLE[method])
    return None


# ── UI actions (fe_actions) ───────────────────────────────────────

#: Every action the UI sends, by its wire ``type``.
FE_ACTIONS: dict[str, str] = {
    "queue_message": "chat.queue",
    "hitl_response": "chat.approvals.answer",
    "hitl_decision": "chat.approvals.answer_all",
    "hitl_response_batch": "chat.approvals.answer_all",
    "command": "commands.run",
    "cancel": "chat.cancel",
    "session_switch": "sessions.open",
    "session_list": "sessions.list",
    "model_switch": "models.current",
    "mcp_toggle": "mcp.connect",
    "stream_end": "chat.streaming_done",
}

FE_ACTIONS_UNREACHABLE: dict[str, str] = {
    "user_message": "as_person",
    "cancel_login": "credentials",
    "shutdown": "shutdown",
}


# ── Broadcasts (be_events, mirroring) ─────────────────────────────

#: Every message the host sends a window, by its wire ``type``.
BROADCASTS: dict[str, str] = {
    # be_events
    "content_delta": "chat.content_delta",
    "tool_started": "chat.tool_started",
    "tool_completed": "chat.tool_completed",
    "tool_error": "chat.tool_error",
    "model_completed": "chat.model_completed",
    "run_started": "chat.run_started",
    "run_completed": "chat.run_completed",
    "streaming_done": "chat.streaming_done",
    "run_error": "chat.run_error",
    "reasoning_started": "chat.reasoning_started",
    "hitl_request": "chat.approvals.requested",
    "task_created": "tasks.created",
    "task_updated": "tasks.updated",
    "task_iteration": "tasks.iteration",
    "task_state_updated": "tasks.snapshot",
    "command_result": "commands.run",
    "status_update": "chat.status_changed",
    "session_list_result": "sessions.listed",
    "session_cleared": "sessions.cleared",
    "info": "chat.info",
    "error": "chat.error",
    "scheduler_event": "scheduler.event",
    "run_paused": "chat.run_paused",
    # mirroring
    "welcome": "windows.opened",
    "typing": "chat.typing",
    "user_message_received": "chat.message_added",
    "requirement_resolved": "chat.approvals.resolved",
    "requirement_details": "chat.approvals.details",
}

#: The value objects that travel *inside* a broadcast rather than as
#: one, by class name. ``TaskSnapshot`` rides ``task_state_updated``,
#: ``SessionListEntry`` rides ``session_list_result``, ``TelemetryStatus`` ``status_update``,
#: ``PIIFinding`` ``run_error``.
BROADCAST_PARTS: dict[str, str] = {
    "PIIFinding": "chat.run_error",
    "TaskSnapshot": "tasks.snapshot",
    "SessionListEntry": "sessions.list",
    "TelemetryStatus": "chat.status",
}


# ── Push channels ─────────────────────────────────────────────────

PUSH: dict[PushChannel, str] = {
    PushChannel.SCHEDULER_STARTED: "scheduler.event",
    PushChannel.SCHEDULER_COMPLETED: "scheduler.event",
    PushChannel.ORCHESTRATE_EVENT: "chat.agent_event",
    PushChannel.LOGIN_STATUS: "account.changed",
    PushChannel.LOGIN_RESULT: "account.changed",
    PushChannel.SESSION_NAMED: "sessions.named",
    PushChannel.PERMISSION_MODE_CHANGED: "permissions.mode_changed",
    PushChannel.OUTPUT_STYLE_CHANGED: "app.display_changed",
    PushChannel.PLAN_SUBMITTED: "plan.changed",
    PushChannel.FILE_EDITED: "chat.file_edited",
    PushChannel.NOTIFICATIONS_CHANGED: "notifications.changed",
    PushChannel.PROCESS_STARTED: "processes.changed",
    PushChannel.PROCESS_LINE: "processes.changed",
    PushChannel.PROCESS_EXITED: "processes.changed",
    PushChannel.BACKGROUND_PROCESS_DONE: "processes.changed",
    PushChannel.WORKFLOW_EVENT: "workflows.changed",
    PushChannel.TODOS_UPDATED: "tasks.todos_changed",
    PushChannel.PLAN_DECIDED: "plan.changed",
    PushChannel.HTTP_RETRY_ATTEMPT: "chat.retry",
    PushChannel.HTTP_RETRY_SUCCEEDED: "chat.retry",
    PushChannel.VISUALIZATION_ACTION_DISPATCHED: "chat.views.action",
    PushChannel.SESSION_STATES_CHANGED: "sessions.states_changed",
    PushChannel.USER_SENTIMENT: "chat.sentiment",
}

PUSH_UNREACHABLE: dict[PushChannel, str] = {
    PushChannel.HOST_SIGNAL: "channel",
    PushChannel.OPEN_EXTERNAL: "channel",
    PushChannel.WINDOW_MODEL_CHANGED: "channel",
    PushChannel.WORKSPACE_TRUST_REQUIRED: "workspace_trust",
    PushChannel.VM_CREDENTIAL: "credentials",
    PushChannel.TERMINAL_OUTPUT: "terminal",
    PushChannel.TERMINAL_EXITED: "terminal",
    PushChannel.FILES_CHANGED: "file_list",
    PushChannel.WORKSPACE_ACCESS_CHANGED: "workspace_access",
}

#: ``UNKNOWN`` is the enum's catch-all for a channel nobody listed,
#: not a channel; the coverage test skips it.
PUSH_NOT_A_CHANNEL = frozenset({PushChannel.UNKNOWN})


def rows() -> set[str]:
    return set(_ROWS)


__all__ = [
    "BROADCASTS",
    "BROADCAST_PARTS",
    "FE_ACTIONS",
    "FE_ACTIONS_UNREACHABLE",
    "NOT_REACHABLE",
    "PUSH",
    "PUSH_NOT_A_CHANNEL",
    "PUSH_UNREACHABLE",
    "RPC",
    "RPC_UNREACHABLE",
    "Unreachable",
    "rows",
    "rpc_destination",
]
