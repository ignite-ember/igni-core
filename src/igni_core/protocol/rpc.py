"""RPC method registry — the wire contract between the TUI client
and the backend server.

Why this exists
---------------

The frontend's :meth:`BackendClient._rpc` sends a string method name
to the backend, which dispatches via a lookup table at startup. The
string is the wire format. Using bare string literals worked while
the surface was small, but:

- Typos surface only at runtime — a misspelled call goes through the
  socket and the backend replies with ``Unknown RPC method``, which
  the client either swallows or surfaces as a one-line error far from
  the typo.
- Renaming a method on the backend silently breaks the client. A
  refactor that misses one call site is invisible until that code path
  fires (often in production, on a user's machine).
- The dispatch table and the client implementations are two
  independent string lists; nothing enforces they stay in sync.

Enums fix all three. Both sides import the same :class:`RpcMethod`
enum; the wire value is the enum member's string value, so the
protocol stays identical (no version bump needed). The dispatch
table's keys and the client's call sites become symbol references —
typos fail at import time, renames bubble through to every reference.

Adding a new RPC
----------------

1. Add an enum member here. The value is the canonical wire name and
   must match the backend method.
2. Implement the method on :class:`BackendServer` (or wherever the
   dispatch lambda routes).
3. Register a dispatch entry in the ``methods()`` of the RPC handler
   class it belongs to (the handlers :class:`RpcRouter` in
   ``backend/rpc_router.py`` merges), keyed by the new enum member.
4. Add the client-side wrapper in :class:`BackendClient` that calls
   ``self._rpc(RpcMethod.X, ...)``.

The ``validate_rpc_table`` helper at the bottom checks that every
enum value is covered by the dispatch table at startup, so an
incomplete registration fails fast rather than at first call.
"""

from __future__ import annotations

from collections.abc import Iterable
from enum import StrEnum


class RpcMethod(StrEnum):
    """Wire-protocol method names for the FE↔BE RPC.

    StrEnum so the value IS the string used on the wire — no
    ``.value`` access needed at call sites (both ``RpcMethod.LOGIN``
    and ``"login"`` compare equal as dict keys / equality checks).
    """

    # ── Workspace trust ───────────────────────────────────────────
    GET_WORKSPACE_TRUST = "get_workspace_trust"
    SET_WORKSPACE_TRUST = "set_workspace_trust"

    # ── MCP ───────────────────────────────────────────────────────
    ENSURE_MCP = "ensure_mcp"
    MCP_CONNECT = "mcp_connect"
    MCP_DISCONNECT = "mcp_disconnect"
    GET_MCP_STATUS = "get_mcp_status"
    GET_MCP_SERVERS = "get_mcp_servers"
    GET_MCP_SERVER_DETAILS = "get_mcp_server_details"
    SET_MCP_TOOL_ENABLED = "set_mcp_tool_enabled"
    # First-use approval of the configured MCP servers, for a window with no
    # terminal to answer the prompt on.
    LIST_MCP_APPROVALS = "list_mcp_approvals"
    SET_MCP_APPROVAL = "set_mcp_approval"
    # Headers one session adds to an MCP server's own (the person's token).
    SET_MCP_SESSION_HEADERS = "set_mcp_session_headers"

    # ── Session / status ──────────────────────────────────────────
    GET_SESSION_ID = "get_session_id"
    GET_RUN_TIMEOUT = "get_run_timeout"
    GET_STATUS = "get_status"
    # The window's own spans, for the organisation's collector.
    TELEMETRY_EXPORT = "telemetry_export"
    GET_PROCESSING = "get_processing"
    GET_CHAT_HISTORY = "get_chat_history"
    SEARCH_CHAT = "search_chat"
    SEARCH_ALL_CHATS = "search_all_chats"
    GET_PENDING_MESSAGES = "get_pending_messages"
    # Explicit interrupted-run record (durable; survives restart).
    # The FE renders these as banners with Retry/Discard/Edit-prompt
    # actions on the assistant bubble that was in-flight when the
    # run stopped.
    GET_INTERRUPTED_RUNS = "get_interrupted_runs"
    # Hard-delete a single interrupted run — used by the FE's
    # "Discard" action.
    DISCARD_INTERRUPTED_RUN = "discard_interrupted_run"
    # Hard-delete a single pending message — the FE's "Discard" on a
    # prompt that never finished.
    DISCARD_PENDING_MESSAGE = "discard_pending_message"
    LIST_SESSIONS = "list_sessions"
    SWITCH_SESSION = "switch_session"
    CANCEL_RUN = "cancel_run"
    CANCEL_AGENT_RUN = "cancel_agent_run"
    SHUTDOWN = "shutdown"

    # ── Compaction / learning ────────────────────────────────────
    COMPACT_IF_NEEDED = "compact_if_needed"
    EXTRACT_LEARNINGS = "extract_learnings"

    # ── /loop continuation ───────────────────────────────────────
    POP_PENDING_LOOP_ITERATION = "pop_pending_loop_iteration"
    CANCEL_PENDING_LOOP = "cancel_pending_loop"
    LOOP_STATUS = "loop_status"
    LOOP_RESUME = "loop_resume"
    LOOP_PAUSE = "loop_pause"

    # ── Skills ────────────────────────────────────────────────────
    GET_SKILL_NAMES = "get_skill_names"
    GET_SKILL_DEFINITIONS = "get_skill_definitions"

    # ── Slash commands (SDK enumeration) ─────────────────────────
    # Mirrors Claude Code's SDK ``slash_commands`` field. Returns
    # built-ins, markdown-authored commands, and user-invocable
    # skills in one snapshot so IDE plugins / completion UIs can
    # paint the full surface without inferring it.
    GET_SLASH_COMMANDS = "get_slash_commands"

    # ── Todo list (CC ``TodoWrite`` parity) ──────────────────────
    # Snapshot of the per-session todo list maintained by the
    # agent's ``todo_write`` tool. The UI polls or refreshes
    # after every turn — there's no push channel yet.
    GET_TODOS = "get_todos"

    # ── Visualization actions (json-render round-trip) ───────────
    # User interacted with a component inside a ``<JsonRenderView>``
    # card (e.g. clicked a Button, changed a Select). The FE
    # forwards the action name + params here. BE keeps the last N
    # events on ``VisualizationActionBus`` and pushes
    # ``visualization_action_dispatched`` to the windows, extensions
    # and SDK programs. The agent is not told: the extension or
    # program that receives it decides whether and when to tell the
    # agent (e.g. by posting a message through the SDK after its own
    # request finishes). Returns ``{ok: bool, action, params}``.
    DISPATCH_VISUALIZATION_ACTION = "dispatch_visualization_action"

    # ── Visualization verdicts (what the card drew) ─────────────
    # The client rendered a card the agent drew and says what it drew
    # of it: which elements it could not draw, and what was wrong with
    # the card's shape. The backend keeps that verdict against the
    # card's spec id and revision, and the visualizer's recap quotes
    # it — so the agent is told what is on the screen rather than what
    # it hoped for. Returns ``{ok, spec_id, revision, drawn, total}``.
    REPORT_VISUALIZATION_VERDICT = "report_visualization_verdict"

    # ── Background-process watcher panel ─────────────────────────
    # The FE's right-side watcher panel surfaces every
    # backgrounded ``run_shell_command`` for view-only tail +
    # explicit stop. Push channels ``process_started`` /
    # ``process_line`` / ``process_exited`` deliver live updates
    # so the panel doesn't poll.
    LIST_BACKGROUND_PROCESSES = "list_background_processes"
    READ_PROCESS_TAIL = "read_process_tail"
    STOP_BACKGROUND_PROCESS = "stop_background_process"

    # ── Plan mode (CC row 50) ────────────────────────────────────
    # Latest plan the agent submitted via ``exit_plan_mode``.
    # Returns ``{latest: str, history: list[str]}``. Empty when
    # the agent hasn't called the tool yet.
    GET_LATEST_PLAN = "get_latest_plan"
    # User clicked Approve on a PlanCard. Persists the decision
    # keyed by the originating run_id, flips permission mode →
    # default, broadcasts ``plan_decided``. Returns
    # ``{run_id, decision, mode_status}``.
    APPROVE_PLAN = "approve_plan"
    # User clicked Refine. Persists the dismissal but keeps the
    # session in plan mode so the user can iterate. Same return
    # shape as APPROVE_PLAN with empty ``mode_status``.
    DISMISS_PLAN = "dismiss_plan"

    # ── Output styles (CC row 52) ────────────────────────────────
    # Discovered output styles + the active one. Returns
    # ``{active: str, styles: [{name, description}, ...]}``.
    # FE uses this to render a picker / status chip.
    GET_OUTPUT_STYLES = "get_output_styles"

    # ── Attachments (drag/drop, paste, OS picker) ────────────────
    UPLOAD_ATTACHMENT = "upload_attachment"

    # ── Hooks ─────────────────────────────────────────────────────
    FIRE_SESSION_START_HOOK = "fire_session_start_hook"
    GET_HOOKS_DETAILS = "get_hooks_details"
    RELOAD_HOOKS = "reload_hooks"

    # ── Scheduler ────────────────────────────────────────────────
    START_SCHEDULER = "start_scheduler"
    EXECUTE_SCHEDULED_TASK = "execute_scheduled_task"
    RUN_SCHEDULED_TASK = "run_scheduled_task"
    CANCEL_SCHEDULED_TASK = "cancel_scheduled_task"
    GET_SCHEDULED_TASKS = "get_scheduled_tasks"
    GET_SCHEDULED_TASK_RUNS = "get_scheduled_task_runs"
    SET_SCHEDULED_TASK_MODE = "set_scheduled_task_mode"
    SET_TIME_ZONE = "set_time_zone"
    CREATE_SCHEDULED_TASK = "create_scheduled_task"
    UPDATE_SCHEDULED_TASK = "update_scheduled_task"
    DELETE_SCHEDULED_TASK = "delete_scheduled_task"
    # The names (never values) of the secrets this VM holds, for a run's `secrets`.
    LIST_SECRET_NAMES = "list_secret_names"  # noqa: S105 — an RPC name, not a credential

    # ── Auth / models / config ───────────────────────────────────
    LOGIN = "login"
    # Where this address's organisation runs igni, read from a record
    # the organisation publishes on its own domain.
    DISCOVER_SERVER = "discover_server"
    # Write that server down, so the next launch knows it.
    SET_SERVER = "set_server"
    # Who is signed in, and their organisation's plan, read from igni
    # server: the account menu's name and badge.
    GET_CLOUD_PLAN = "get_cloud_plan"
    RELOAD_CLOUD_CREDENTIALS = "reload_cloud_credentials"
    CLEAR_CLOUD_CREDENTIALS = "clear_cloud_credentials"
    SWITCH_MODEL = "switch_model"
    GET_MODEL_REGISTRY = "get_model_registry"
    GET_DISPLAY_CONFIG = "get_display_config"
    GET_GROUP_POLICY = "get_group_policy"
    TOGGLE_VERBOSE = "toggle_verbose"

    # ── Permissions ──────────────────────────────────────────────
    CHECK_PERMISSION = "check_permission"
    SAVE_PERMISSION_RULE = "save_permission_rule"
    GET_PERMISSION_MODE = "get_permission_mode"
    SET_PERMISSION_MODE = "set_permission_mode"

    # ── Misc ──────────────────────────────────────────────────────
    CHECK_FOR_UPDATE = "check_for_update"

    # ── GUI-client parity (TUI does these FE-side) ────────────────
    # @-mention file completions — webviews can't touch the FS, so
    # the FileIndex runs in the BE for them.
    COMPLETE_FILES = "complete_files"
    # $-prefix shell mode — the TUI spawns the shell in its own
    # process; GUI shells route it through the BE (same machine,
    # same user, the SESSION's project dir as cwd).
    RUN_SHELL = "run_shell"
    # Bind/create a session, optionally in a specific project
    # directory. Handled at the session-pool level (backend/__main__
    # dispatch), NOT by per-runtime tables — the per-runtime entry is
    # a guard stub.
    ATTACH_SESSION = "attach_session"
    # Directory listing for the GUI folder browser (picking a
    # project dir for a new session). Webviews can't touch the FS.
    LIST_DIRS = "list_dirs"
    # Open the OS-native folder dialog ON THE BE's machine (same
    # machine — loopback transport) and return the chosen path.
    # Lets even plain browser tabs use the real OS picker; the
    # in-app browser is the last-resort fallback (headless Linux).
    PICK_DIR_NATIVE = "pick_dir_native"
    # The directory the session is locked to (tools + shell cwd).
    GET_PROJECT_DIR = "get_project_dir"

    # ── Agents ────────────────────────────────────────────────────
    GET_AGENT_DETAILS = "get_agent_details"
    PROMOTE_EPHEMERAL_AGENT = "promote_ephemeral_agent"
    DISCARD_EPHEMERAL_AGENT = "discard_ephemeral_agent"

    # ── Skills ────────────────────────────────────────────────────
    GET_SKILL_DETAILS = "get_skill_details"

    # ── File access (sandboxed to project/.igni) ────────────────
    READ_FILE = "read_file"
    READ_FILE_BYTES = "read_file_bytes"
    TRUNCATE_HISTORY = "truncate_history"
    SEARCH_CODE = "search_code"

    # ── Conversation ──────────────────────────────────────────────
    COUNT_CONTEXT_TOKENS = "count_context_tokens"
    #: The ``/ctx`` page's numbers. ``count_context_tokens`` answers
    #: "how big", this answers "made of what" — the split ``/compact``
    #: can shrink versus the floor it cannot.
    GET_CONTEXT_BREAKDOWN = "get_context_breakdown"

    # ── Workflows (CC ``/workflows`` parity) ───────────────────────
    # The BE acts as a runner for ``.igni/workflows/*.mjs``
    # scripts — the same ones ClaudeCode drives. Discovery returns
    # the meta block of every workflow; ``run_workflow`` spawns
    # one, returns the ``workflow_run_id`` immediately, and
    # streams progress on the ``workflow_event`` push channel.
    # ``cancel_workflow`` stops a running subprocess cleanly
    # (writes a cancel message, escalates to SIGTERM after a
    # grace period).
    LIST_WORKFLOWS = "list_workflows"
    RUN_WORKFLOW = "run_workflow"
    CANCEL_WORKFLOW = "cancel_workflow"
    GET_WORKFLOW_RUN = "get_workflow_run"
    LIST_WORKFLOW_RUNS = "list_workflow_runs"
    LIST_WORKFLOW_EVENTS = "list_workflow_events"
    RETRY_WORKFLOW_RUN = "retry_workflow_run"
    RESUME_WORKFLOW_RUN = "resume_workflow_run"
    LIST_WORKFLOW_WAITS = "list_workflow_waits"
    ANSWER_WORKFLOW_ASK = "answer_workflow_ask"

    # ── Plugins ───────────────────────────────────────────────────
    GET_PLUGIN_DETAILS = "get_plugin_details"
    GET_PLUGIN_CONTENTS = "get_plugin_contents"
    PREVIEW_PLUGIN = "preview_plugin"
    SET_PLUGIN_ENABLED = "set_plugin_enabled"
    INSTALL_PLUGIN = "install_plugin"
    UPDATE_PLUGIN = "update_plugin"
    REMOVE_PLUGIN = "remove_plugin"
    GET_MARKETPLACES = "get_marketplaces"
    ADD_MARKETPLACE = "add_marketplace"
    REMOVE_MARKETPLACE = "remove_marketplace"
    REFRESH_MARKETPLACES = "refresh_marketplaces"

    # ── Extensions ────────────────────────────────────────────────
    #
    # Only the *base* side of the extension surface lives in this
    # enum. An extension's own methods are ``ext.<id>.<method>`` and
    # are deliberately not members: they arrive with a manifest
    # rather than at import time, and making them members would give
    # up the exhaustiveness guarantee this enum exists for. They are
    # routed by prefix instead — see
    # :mod:`igni_core.extensions.rpc`.
    LIST_EXTENSIONS = "list_extensions"
    SET_EXTENSION_SETTINGS = "set_extension_settings"

    # ── Notifications ─────────────────────────────────────────────
    #
    # The floor's, not any extension's (igni server's
    # ``docs/service-identity.md`` §10): what igni server delivered to
    # whoever is signed in, merged with what extensions on this
    # machine told the host. See :mod:`igni_core.notifications`.
    NOTIFICATIONS_LIST = "notifications_list"
    NOTIFICATIONS_COUNTS = "notifications_counts"
    NOTIFICATIONS_MARK_READ = "notifications_mark_read"

    # ── The host object model ─────────────────────────────────────
    #
    # How an extension's *page* reaches ``docs/HOST_OBJECT_MODEL.md``:
    # the bridge forwards ``bridge.host.…`` here, with the frame's
    # extension as ``caller``, and the host answers from the same
    # :class:`~igni_core.extensions.host.model.HostModel` the
    # extension's process reaches over its loopback socket
    # (``handle_page``, then ``handle(request, caller)``). Pool-level,
    # like ``attach_session``: the model spans every session.
    HOST_MODEL = "host_model"
    # How a *window* reaches its own part of the host model: it hydrates
    # its model, and writes every change its views make, here
    # (:class:`~igni_core.extensions.host.window_rpc.WindowModelRpc`) — the
    # same :class:`~igni_core.extensions.host.windows.Windows` an
    # extension's ``host.ui`` writes. Pool-level: a window spans
    # sessions. See ``clients/web/src/clientState.ts``.
    WINDOW_MODEL = "window_model"
    # An extension's *page* asking for a token for its own service
    # (``bridge.service``), with the frame's extension as ``caller``.
    # The audience is the service recorded on that extension's UI
    # origin, never an argument — see
    # :class:`~igni_core.extensions.service_token.PageServiceTokens`.
    # Pool-level: a token is the person's, not a session's.
    EXTENSION_SERVICE_TOKEN = "extension_service_token"  # noqa: S105 — an RPC method's name, not a secret
    # Events a service sent its extension for this producer, handed in by
    # the platform (the gateway, in the cloud): each starts or resumes the
    # agent's run once (``extensions/service_events.py``). Answers which
    # to acknowledge. Pool-level: an event is the producer's, not a
    # session's.
    DELIVER_SERVICE_EVENTS = "deliver_service_events"
    # The gateway handing a producer's VM the person's own session when
    # they sign in through it, for igni to exchange for the VM's own
    # credential (igni server's service-identity §16). Pool-level: the
    # credential is the VM's. Answers the credential's state.
    VM_SIGN_IN = "vm_sign_in"
    # igni's window lets a program answer approval requests: a token for
    # it, held in memory (``backend/standing_policy.py``).
    MINT_APPROVER_TOKEN = "mint_approver_token"  # noqa: S105 — an RPC method's name, not a secret
    REVOKE_APPROVER_TOKENS = "revoke_approver_tokens"  # noqa: S105 — an RPC method's name, not a secret
    # What each chat is doing and whether the person has seen its last
    # run (``backend/session_state_watch.py``). Pool-level: the sidebar
    # lists every chat, and what the person has seen is theirs, not a
    # session's.
    LIST_SESSION_STATES = "list_session_states"
    MARK_SESSION_SEEN = "mark_session_seen"
    # The interactive terminal (``backend/terminal``): a shell on igni's
    # machine, opened for a chat and reached by the windows showing it.
    # Pool-level: the registry is the pool's, and a terminal outlives the
    # connection that opened it.
    TERMINAL_OPEN = "terminal_open"
    TERMINAL_LIST = "terminal_list"
    TERMINAL_ATTACH = "terminal_attach"
    TERMINAL_INPUT = "terminal_input"
    TERMINAL_RESIZE = "terminal_resize"
    TERMINAL_CLOSE = "terminal_close"

    # Whether a client may offer the terminal and the project's files
    # (``backend/pool_rpcs/workspace_access.py``).
    GET_WORKSPACE_ACCESS = "get_workspace_access"


class RpcScope(StrEnum):
    """What one call acts on.

    ``SESSION``: the session the request is routed to — the envelope's
    ``session_id``, or the default session when it is empty — or one it
    names in its arguments. ``IGNI``: igni as a whole (the machine, the
    account, every session), whichever session the request is routed to.
    """

    SESSION = "session"
    IGNI = "igni"


class RpcDuration(StrEnum):
    """How long a call takes to answer, as a class a client sets its
    timeout by (:attr:`timeout_seconds`)."""

    INSTANT = "instant"
    IO = "io"
    NETWORK = "network"
    LONG = "long"
    PERSON = "person"

    @property
    def doc(self) -> str:
        return _DURATION_DOCS[self][0]

    @property
    def timeout_seconds(self) -> int | None:
        """A timeout that leaves a healthy call room; ``None``: none."""
        return _DURATION_DOCS[self][1]


_DURATION_DOCS: dict[RpcDuration, tuple[str, int | None]] = {
    RpcDuration.INSTANT: ("Answered from what igni holds in memory, at once.", 10),
    RpcDuration.IO: (
        "Reads or writes the project, the session's database or the disk; a few seconds at most.",
        30,
    ),
    RpcDuration.NETWORK: (
        "Asks a server — igni server, an MCP server, PyPI — and waits for its answer.",
        60,
    ),
    RpcDuration.LONG: (
        "Runs something that takes as long as it takes: a git clone, the agent, a shell "
        "command, a model summarising.",
        600,
    ),
    RpcDuration.PERSON: ("Waits for the person, who may take their time.", None),
}


class RpcAccess(StrEnum):
    """Who may make a call, as igni enforces it.

    * ``client`` — any connection igni admitted.
    * ``approver`` — igni's window, or a connection standing as an approver.
    * ``window`` — a connection standing as igni's window only.
    * ``page`` — an extension's page, through a window that sets the
      request's ``caller``, where the deployment lets a connection speak
      for an extension.
    * ``platform`` — the platform. Where the deployment requires it (the
      cloud), only on the gateway's control connection; elsewhere any
      connection.

    A connection's standing is decided once, at the WebSocket handshake,
    by the token it offers:

    * **Local client, on the desktop.** igni's desktop app launches igni
      with a per-launch secret that only the app holds, so only the app's
      own window stands as the window. A client attaching with the token
      igni publishes in its owner-only lockfile stands as a *program*: it
      reaches every ``client`` call and the ``platform`` calls (the
      desktop does not require a control connection for them), and is
      refused every ``window`` and ``approver`` call, every approval
      answer (``hitl_response``), any ``caller``, and the window-only
      slash commands. A client given an approver token (minted in igni's
      window with ``mint_approver_token``) stands as an *approver*: it
      also answers approval requests and calls ``approve_plan``, each
      time once — no saved rule, no permission-mode change. It still
      reaches no ``window`` call.
    * **Local client, igni started by hand.** With no launcher to give it
      a secret, igni mints its own window token and prints it once to the
      terminal; the connection that offers it stands as the window, and
      the lockfile's program token makes a program, as on the desktop.
    * **Local client, igni started with the development switch**
      (``IGNI_DEV_NO_WS_TOKEN=1``): no token at all, so every connection
      stands as the window and reaches ``client``, ``approver`` and
      ``window`` calls.
    * **Through Fleet's gateway** (a cloud VM): the gateway authenticates
      the client — with a person's key or an app's — and igni on the VM
      takes no token, so every connection stands as the window and
      reaches ``client``, ``approver`` and ``window`` calls alike; igni
      cannot tell a person's key from an app's. No connection there may
      speak for an extension, so ``page`` calls are refused, and the
      ``platform`` calls are taken only from the gateway's control
      connection, which a client never has.
    """

    CLIENT = "client"
    APPROVER = "approver"
    WINDOW = "window"
    PAGE = "page"
    PLATFORM = "platform"


def validate_rpc_table(registered_keys: Iterable[str]) -> None:
    """Raise if any :class:`RpcMethod` member is missing from the
    backend's dispatch table.

    Called once at backend startup (by ``RpcRouter.build_table``).
    Catches the "added enum member, forgot to register handler" mistake
    immediately instead of at first call from the client. Equivalent
    in spirit to mypy's ``assert_never`` for exhaustive matching.
    """
    registered = set(registered_keys)
    missing = {m.value for m in RpcMethod} - registered
    if missing:
        raise RuntimeError(
            "RPC dispatch table is missing handlers for "
            f"{sorted(missing)!r}. Every RpcMethod enum value must "
            "have a corresponding entry in an RPC handler's `methods()` "
            "merged by `RpcRouter.build_table` (backend/rpc_router.py)."
        )
