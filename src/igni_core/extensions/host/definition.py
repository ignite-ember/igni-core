"""The host object model: every object, property, signal and method.

This is the description ``docs/HOST_OBJECT_MODEL.md`` promises — the
one place the model is written down. igni-core publishes it as
``docs/host-schema.json`` (:mod:`igni_core.extensions.host.published`);
igni-sdk generates the Python SDK (``packages/igni-extension``) and the
TypeScript bridge (``packages/extension-bridge``) from its copy, and
``tests/test_the_host_model_covers_the_app.py`` holds it against every
RPC method, UI action and broadcast igni has.

**Changing this file is changing a promise** (EXTENSIBILITY §8). Bump
:data:`SCHEMA_VERSION`: minor for an added member, major for a changed
or removed one, patch for the members' own wording, publish it (``make
contracts``) and refresh igni-sdk's copy.

Types written ``json`` are the host's report of something whose shape
is not part of the promise yet — a plugin's details, an MCP server's
tool list. They are the next members to be typed, and typing one is a
minor version.
"""

from __future__ import annotations

from igni_core.extensions.events import HostTopic
from igni_core.extensions.host.spec import (
    HostSchema,
    ObjectSpec,
    PermissionSpec,
    field,
    method,
    param,
    prop,
    signal,
    typedef,
)

#: What ``host.workspace.open`` opens: documents, never a program or a
#: bundle, since the host opens it outside the extension's sandbox.
OPENABLE_SUFFIXES = frozenset(
    {"csv", "gif", "htm", "html", "jpeg", "jpg", "md", "pdf", "png", "svg", "txt", "webp"}
)

#: The model's version. Semver; see the module docstring.
SCHEMA_VERSION = "1.20.0"

# ── Permissions ───────────────────────────────────────────────────

PERMISSIONS = (
    PermissionSpec(name="app", doc="igni's display settings, version and connection."),
    PermissionSpec(
        name="decide",
        doc="Ask igni's local decision model (Laya) typed questions about text it sends. "
        "Runs on this machine; nothing leaves it.",
    ),
    PermissionSpec(
        name="links",
        doc="Open https links in the person's browser, from the window it is asked about.",
    ),
    PermissionSpec(
        name="files.open",
        doc="Open a document in the project with the application this machine opens it "
        "with, as the person would by double-clicking it. Only a file the workspace grant "
        "reaches, and only a document (`host.workspace.open`).",
    ),
    PermissionSpec(
        name="ui",
        doc="The windows and what is on screen in them: page, sidebar, composer, and so on.",
    ),
    PermissionSpec(name="sessions", doc="The list of sessions, and which one is open."),
    PermissionSpec(
        name="sessions.post",
        doc="Post messages and show blocks in any session of this project, not only the "
        "one on screen — labelled as this extension, without switching what the person "
        "sees. Needed besides `chat.post` or `chat.append`.",
    ),
    PermissionSpec(name="chat.read", doc="The conversation: messages, runs, status, todos."),
    PermissionSpec(
        name="chat.post",
        doc="Post messages in the chat, labelled as this extension, for the agent to answer.",
    ),
    PermissionSpec(
        name="chat.append",
        doc="Show its own blocks in the transcript (never sent to the model), and see the "
        "chat's interactive views.",
    ),
    PermissionSpec(
        name="chat.control",
        doc="Steer a run: cancel, truncate, compact, approve a plan, drive /loop.",
    ),
    PermissionSpec(name="chat.approvals", doc="See and answer the agent's requests to act."),
    PermissionSpec(name="commands", doc="Slash commands and skills: list and run them."),
    PermissionSpec(name="agents", doc="Agent definitions; promote or discard ephemeral ones."),
    PermissionSpec(name="workflows", doc="List, run and cancel workflows."),
    PermissionSpec(name="scheduler", doc="Scheduled tasks: list, start, run now, cancel."),
    PermissionSpec(name="processes", doc="Background shells: list, tail, stop, run."),
    PermissionSpec(
        name="workspace",
        doc="The project, through the host. Granted by `permissions.workspace` (read or "
        "write), limited to `workspacePaths` — not by a `permissions.host` entry.",
    ),
    PermissionSpec(name="models", doc="The model registry, and which model is in use."),
    PermissionSpec(
        name="models.complete",
        doc="Ask the model in use to write text from a prompt the extension sends: one answer, "
        "with no tools and nothing of the person's chats. It is billed as the person's own use.",
    ),
    PermissionSpec(name="mcp", doc="MCP servers: status, connect, disconnect, tools."),
    PermissionSpec(name="plugins", doc="Plugins and marketplaces: read, install, remove."),
    PermissionSpec(
        name="extensions",
        doc="Every installed extension and its state. Read-only: an extension only ever "
        "changes its own settings.",
    ),
    PermissionSpec(name="hooks", doc="Hook details; reload hooks."),
    PermissionSpec(name="permissions", doc="Permission rules and mode; check and save rules."),
    PermissionSpec(name="policy", doc="The group policy in force."),
    PermissionSpec(
        name="account",
        doc="Whether someone is signed in, and starting or ending the person's own "
        "sign-in. Never the session or any credential.",
    ),
    PermissionSpec(
        name="notifications",
        doc="Every notification, from every source. Without it an extension sees and "
        "marks only its own.",
    ),
)

# ── Value types ───────────────────────────────────────────────────

TYPES = (
    typedef(
        "Change",
        "One change anywhere in the model, as `host.changed` reports it.",
        field("path", "str", "The member that changed, `object.member`."),
        field("value", "json", "Its new value."),
        field("window", "str | None", "The window, for a per-window member.", optional=True),
    ),
    typedef(
        "Display",
        "How igni presents the conversation.",
        field("verbose", "bool", "Whether routing detail is shown."),
        field("output_style", "str", "The active output style; empty for none."),
        field("output_styles", "list[str]", "The styles that can be chosen."),
        field("color_theme", "str", "`auto`, `light` or `dark`."),
        field("show_reasoning", "bool", "Whether the agent's reasoning is shown."),
        field("show_tool_calls", "bool", "Whether the agent's tool calls are shown."),
    ),
    typedef(
        "Connection",
        "Whether igni can reach a model and its server.",
        field("cloud_connected", "bool", "Whether igni can reach igni server."),
        field("model_configured", "bool", "False when runs would reach no model."),
    ),
    typedef(
        "UpdateInfo",
        "A newer igni than the one running.",
        field("current_version", "str", "The version running now."),
        field("latest_version", "str", "The version on offer."),
        field("download_url", "str", "Where to get it."),
    ),
    typedef(
        "StateChange",
        "One key of an extension's own state.",
        field("key", "str", "The key that changed."),
        field("value", "str | None", "`None` when the key was deleted.", optional=True),
    ),
    typedef(
        "WindowInfo",
        "One igni window: a desktop window or a browser tab.",
        field("id", "str", "Stable across reloads of the same window."),
        field("kind", "str", "`tauri` or `web`."),
        field("connected", "bool", "Whether the window is connected now."),
        field("focused", "bool", "Whether the person is using this window: it has focus."),
        field("session_id", "str | None", "The session it shows.", optional=True),
        field("project_dir", "str | None", "The folder it shows; `None` for none.", optional=True),
    ),
    typedef(
        "Page",
        "One level of a window's page stack.",
        field("kind", "str", "`plugins`, `extensions`, an extension's page kind, …"),
        field("label", "str", "The name shown for this page."),
        field(
            "params",
            "dict[str, str]",
            "The page's parameters, as text: what the page was opened with.",
            optional=True,
        ),
    ),
    typedef(
        "Route",
        "Where a window is: its page stack, empty for the chat.",
        field("window", "str", "The window the route belongs to."),
        field("pages", "list[Page]", "The page stack; empty when the chat is showing."),
    ),
    typedef(
        "Panel",
        "The panel open over a window's chat: `notifications`, `search` (find in the "
        "conversation), `login` or `dir-picker`. One at a time.",
        field(
            "kind",
            "str",
            "What kind of panel this is: `notifications`, `search`, `login` or `dir-picker`.",
        ),
        field(
            "params",
            "dict[str, json]",
            "The panel's own parameters: what the panel shows, in the panel's own shape.",
            optional=True,
        ),
    ),
    typedef(
        "PanelChange",
        "A window's panel opened or closed.",
        field("window", "str", "The window whose panel changed."),
        field("panel", "Panel | None", "The panel now open; `None` when it closed.", optional=True),
    ),
    typedef(
        "Sidebar",
        "A window's sidebar.",
        field("open", "bool", "Whether the sidebar is open."),
        field("width", "int | None", "Its width in pixels; `None` for igni's own.", optional=True),
        field(
            "section",
            "str | None",
            "The part of it in view: `links` (the destinations) or `sessions`.",
            optional=True,
        ),
    ),
    typedef(
        "SidebarChange",
        "A window's sidebar changed.",
        field("window", "str", "The window whose sidebar changed."),
        field("sidebar", "Sidebar", "The sidebar as it now is."),
    ),
    typedef(
        "Preview",
        "The file previewed in a window.",
        field("path", "str", "The path of the file being previewed."),
    ),
    typedef(
        "PreviewChange",
        "A window's preview changed.",
        field("window", "str", "The window whose preview changed."),
        field(
            "preview",
            "Preview | None",
            "The file previewed; `None` when the preview closed.",
            optional=True,
        ),
    ),
    typedef(
        "SelectionState",
        "What is selected in a window. Each part is independent; `None` for nothing.",
        field(
            "message_id",
            "str | None",
            "The highlighted message, by the run it belongs to (`run_id` in "
            "`chat.messages` and the run signals).",
            optional=True,
        ),
        field("text", "str | None", "Text selected in the transcript.", optional=True),
        field(
            "file", "str | None", "The file last picked: a file pill, a reference.", optional=True
        ),
    ),
    typedef(
        "SelectionChange",
        "A window's selection changed.",
        field("window", "str", "The window whose selection changed."),
        field("selection", "SelectionState", "What is selected now."),
    ),
    typedef(
        "Composer",
        "A window's composer.",
        field("text", "str", "The draft, without the mode's `/` or `$`."),
        field(
            "attachments",
            "list[str]",
            "The files the draft refers to (`@path`), in order.",
            optional=True,
        ),
        field(
            "mode",
            "str | None",
            "`chat`, `command` (a slash command) or `shell` (a `$` line).",
            optional=True,
        ),
    ),
    typedef(
        "ComposerChange",
        "A window's draft changed.",
        field("window", "str", "The window whose draft changed."),
        field("composer", "Composer", "The composer as it now is."),
    ),
    typedef(
        "Workspace",
        "What a window's dock shows for the session it shows: that session's own open "
        "files, file tree and terminal tab. Each session has its own; showing another "
        "session shows its workspace.",
        field("files", "list[str]", "The files open as tabs, in the order opened."),
        field("active_file", "str | None", "The file the viewer shows.", optional=True),
        field(
            "folder",
            "str | None",
            "Where the file tree is: a folder (ending in `/`) or what it searches for; "
            "empty for the project's root.",
            optional=True,
        ),
        field(
            "terminal",
            "str | None",
            "The terminal tab shown, by its `terminal_id`.",
            optional=True,
        ),
    ),
    typedef(
        "WorkspaceChange",
        "A window's workspace changed, or it showed another session's.",
        field("window", "str", "The window whose workspace changed."),
        field("workspace", "Workspace", "The workspace as it now is."),
    ),
    typedef(
        "Toast",
        "A transient message on screen.",
        field("type", "str", "Always `toast`: what this is."),
        field("id", "str", "The toast's own id: two writers cannot collide."),
        field("text", "str", "Its first line."),
        field("kind", "str", "`info`, `success`, `warning` or `error`."),
        field("body", "str | None", "A second line.", optional=True),
        field("target", "Page | None", "Where clicking it goes.", optional=True),
        field(
            "source", "str | None", "The extension that showed it; `None` for igni.", optional=True
        ),
    ),
    typedef(
        "ToastChange",
        "A toast appeared or went away.",
        field("window", "str", "The window the toast is on."),
        field("toast", "Toast", "The toast itself."),
    ),
    typedef(
        "Dialog",
        "A dialog on screen: igni's own (`spec.kind` is `update`) or an extension's "
        "(`show_dialog`). One at a time; a new one replaces the last, which closes "
        "unanswered.",
        field("type", "str", "Always `dialog`: what this is."),
        field("id", "str", "The dialog's own id: two writers cannot collide."),
        field("spec", "json", "What the dialog shows: igni's own spec, or an extension's."),
        field("source", "str | None", "The extension that asked; `None` for igni.", optional=True),
    ),
    typedef(
        "DialogChange",
        "A dialog opened or closed.",
        field("window", "str", "The window the dialog is on."),
        field("dialog", "Dialog", "The dialog itself."),
        field(
            "answer",
            "json",
            "What the person answered, when it closed: `{button, value}`; `None` when "
            "it was dismissed or replaced.",
            optional=True,
        ),
    ),
    typedef(
        "Scroll",
        "Where a window's transcript is scrolled to.",
        field(
            "message_id",
            "str | None",
            "The message at the top of the view, by its run; `None` for none.",
            optional=True,
        ),
        field("at_bottom", "bool", "Following the newest message."),
        field("window", "str | None", "The window, in a signal.", optional=True),
    ),
    typedef(
        "SessionInfo",
        "One session, as the session list shows it.",
        field("session_id", "str", "The session's id."),
        field("name", "str", "Its name; empty while it has none."),
        field("created_at", "int", "When it was created, in Unix seconds."),
        field("updated_at", "int", "When it last changed, in Unix seconds."),
        field("run_count", "int", "How many runs it has had."),
        field("summary", "str", "The summary that stands in for the conversation so far."),
        field("agent_name", "str", "The agent it belongs to; most sessions are the main agent's."),
    ),
    typedef(
        "SessionChange",
        "A window moved to another session.",
        field("session_id", "str", "The session the window moved to."),
        field(
            "window", "str | None", "The window that moved; `None` when none did.", optional=True
        ),
    ),
    typedef(
        "SessionList",
        "The session list, as it was just read.",
        field("sessions", "list[SessionInfo]", "The sessions, as they were just read."),
    ),
    typedef(
        "SessionCleared",
        "`/clear`: a session carries on under a new id.",
        field("session_id", "str", "The session that was cleared."),
        field(
            "new_session_id", "str", "The session's id from now on; it may be the same as before."
        ),
        field(
            "summary",
            "str",
            "The summary that now stands in for the earlier conversation; empty when there is none.",
        ),
    ),
    typedef(
        "SessionNamed",
        "A session was given its name.",
        field("session_id", "str", "The session that was named."),
        field("name", "str", "The name it was given."),
    ),
    typedef(
        "SessionState",
        "What one chat is doing, and whether it has a finished run the person has not seen.",
        field("session_id", "str", "The chat's session id."),
        field("state", "str", "`idle`, `waiting` or `running`."),
        field("waiting_approvals", "int", "How many approvals in the chat wait on the person."),
        field(
            "unread",
            "bool",
            "A run finished after the person last looked at the chat. Read state is the "
            "person's, across windows and devices.",
        ),
        field(
            "last_message_at",
            "int",
            "When a message last went in or a reply came out, in Unix milliseconds; `0` when "
            "none was recorded.",
        ),
    ),
    typedef(
        "SessionStates",
        "The chats that are running, waiting or unread; any other chat is idle and read.",
        field(
            "sessions",
            "list[SessionState]",
            "The chats that are running, waiting or unread, each once.",
        ),
        field("cause", "str", "`activity`: a run moved. `seen`: a chat was marked seen."),
    ),
    typedef(
        "SessionAttached",
        "A session bound, and the folder it works in.",
        field("session_id", "str", "The session that was made live."),
        field("project_dir", "str", "The folder it works in."),
    ),
    typedef(
        "ChatMessage",
        "A message posted in a chat.",
        field("session_id", "str", "The session the message was posted in."),
        field("text", "str", "The message's text."),
        field("queued", "bool", "For the next turn rather than now."),
        field(
            "from_extension",
            "str | None",
            "The extension that posted it, or whose service sent it; `None` for the person.",
            optional=True,
        ),
        field(
            "from_service",
            "str | None",
            "The client id of the service that sent it, when the extension's service did "
            "(a message item, posted as sent); `None` for a post an extension made itself "
            "and for the person's.",
            optional=True,
        ),
    ),
    typedef(
        "HistoryChange",
        "Turns were removed from a session's history.",
        field("session_id", "str", "The session the turns were removed from."),
        field("what", "str", "`truncated` or `discarded`."),
        field("run_id", "str", "The run removed from, or the message discarded."),
    ),
    typedef(
        "ContentDelta",
        "A piece of the agent's answer as it streams.",
        field("session_id", "str", "The session the answer is streaming in."),
        field("text", "str", "The next piece of text, to append to the earlier ones."),
        field(
            "thinking",
            "bool",
            "True when the text is the model's reasoning rather than its visible reply.",
        ),
    ),
    typedef(
        "RunRef",
        "Which run.",
        field("session_id", "str", "The session the run is in."),
        field("run_id", "str", "The run's id."),
        field("parent_run_id", "str", "Set for a sub-agent's run."),
    ),
    typedef(
        "RunStart",
        "A run started.",
        field("session_id", "str", "The session the run is in."),
        field("run_id", "str", "The run's id."),
        field(
            "parent_run_id",
            "str",
            "The run that delegated this one; empty for the main agent's own runs.",
        ),
        field("agent_name", "str", "The agent the run is."),
        field("model", "str", "The model the run uses."),
    ),
    typedef(
        "Run",
        "A finished run.",
        field("session_id", "str", "The session the run was in."),
        field("run_id", "str", "The run's id."),
        field(
            "parent_run_id",
            "str",
            "The run that delegated this one; empty for the main agent's own runs.",
        ),
        field("input_tokens", "int", "Tokens the model read."),
        field("output_tokens", "int", "Tokens the model wrote."),
        field("reasoning_tokens", "int", "Of those, the tokens the model spent on reasoning."),
        field("duration", "float", "Seconds."),
        field(
            "changed_files",
            "list[str]",
            "Files the run edited, relative to the project — only those within the "
            "extension's workspace grant, and none without one.",
        ),
    ),
    typedef(
        "RunFailure",
        "A run stopped with an error.",
        field("session_id", "str", "The session the run was in."),
        field("error", "str", "Why it stopped."),
    ),
    typedef(
        "Approval",
        "The agent asking to act.",
        field("requirement_id", "str", "The request's id: the answer names it."),
        field("session_id", "str", "The session the request was made in."),
        field("tool_name", "str", "The tool asked about."),
        field("friendly_name", "str", "The tool's name as the person sees it."),
        field("tool_args", "json", "The arguments the tool was about to be called with."),
        field("details", "str", "Why the agent is asking, in a sentence."),
        field("agent_path", "list[str]", "Which sub-agent is asking, outermost first."),
        field(
            "editable",
            "bool",
            "True when an answer may carry `edited_args`: the person's own arguments for the call.",
        ),
    ),
    typedef(
        "RunPause",
        "A run waiting on approvals.",
        field("session_id", "str", "The session the run is in."),
        field("run_id", "str", "The run that is waiting."),
        field("requirements", "list[Approval]", "The requests it waits on."),
    ),
    typedef(
        "PermissionModeState",
        "A session's permission mode and what the policy lets it be.",
        field("mode", "str", "The mode now, by its wire value."),
        field("label", "str", "The mode's name as igni's window shows it, e.g. `Auto`."),
        field("started_in", "str", "The mode the session started in."),
        field("allowed", "list[str]", "The modes the policy lets the session switch to now."),
        field(
            "locked_by",
            "str | None",
            "`organisation` (managed settings), `group` (group policy), or `None`.",
        ),
    ),
    typedef(
        "ApprovalResolved",
        "An approval was answered, by anyone.",
        field("session_id", "str", "The session the request was made in."),
        field("requirement_id", "str", "The request that was answered."),
        field("edited", "bool", "True when it was approved with the person's own arguments."),
    ),
    typedef(
        "ApprovalChange",
        "An approval began or stopped waiting on a person — however it ended: answered "
        "in a window or through the API, after a restart, or dropped with its run.",
        field("session_id", "str", "The session the request was made in."),
        field("requirement_id", "str", "The request that appeared or went away."),
        field("run_id", "str", "The run it belongs to."),
        field("state", "str", "`waiting` or `resolved`."),
        field("origin", "str", "`main` (the main agent) or `sub_agent`."),
        field("tool_name", "str", "The tool asked about; empty when resolved."),
    ),
    typedef(
        "SessionActivity",
        "One session's share of `Activity`.",
        field("session_id", "str", "The session's id."),
        field("state", "str", "`idle`, `waiting` or `running`."),
        field("waiting_approvals", "int", "How many approvals in the chat wait on the person."),
    ),
    typedef(
        "Activity",
        "Whether igni is doing anything. A run waiting only on a person — on an approval, "
        "its own or a sub-agent's — is `waiting`, not `running`: nothing happens until the "
        "decision, so the process may be suspended and the decision wakes it.",
        field("state", "str", "`idle`, `waiting` or `running`."),
        field("suspendable", "bool", "Nothing is running and nothing is busy."),
        field("waiting_approvals", "int", "How many approvals wait on the person, in all."),
        field("sessions", "list[SessionActivity]", "Each session's share of the activity."),
        field(
            "busy",
            "list[BusyLease]",
            "What holds igni busy outside a run's turn: calls out, scheduled tasks, "
            "processes, extensions that said they are working (`self.busy`).",
        ),
        field(
            "wake_at",
            "str | None",
            "When something is next due while nothing runs (ISO 8601, UTC): when a "
            "suspended igni should be woken.",
        ),
    ),
    typedef(
        "BusyLease",
        "One thing igni is busy with. A lease with `expires_at` stops counting then, "
        "whether or not it was let go.",
        field("id", "str", "The lease's id: one extension's `reason` holds one lease."),
        field(
            "kind",
            "str",
            "`post_run`, `model_call`, `http_call`, `mcp_call`, `extension_call`, "
            "`scheduled_task`, `process`, `monitor`, `extension` or `background`.",
        ),
        field("holder", "str", "Who holds it: an extension id, a server, a task."),
        field("reason", "str", "What the extension is busy with, in its own words."),
        field("since", "str", "ISO 8601."),
        field("expires_at", "str | None", "ISO 8601; `None` until let go."),
    ),
    typedef(
        "ApprovalDetails",
        "The reason for an approval, arriving after it.",
        field("session_id", "str", "The session the request was made in."),
        field("requirement_id", "str", "The request the reason belongs to."),
        field("details", "str", "Why the agent is asking, in a sentence."),
    ),
    typedef(
        "ApprovalAnswer",
        "One answer to one approval.",
        field("requirement_id", "str", "The request the answer is for."),
        field("action", "str", "`confirm` or `reject`."),
        field(
            "choice", "str", "`once`, `always` or `similar`; empty with `reject`.", optional=True
        ),
        field(
            "edited_args",
            "dict[str, json] | None",
            "With `confirm` and `once`, for an `editable` request: the arguments to run it with.",
            optional=True,
        ),
    ),
    typedef(
        "ToolCall",
        "The agent started calling a tool.",
        field("session_id", "str", "The session the call was made in."),
        field("run_id", "str", "The run that made it."),
        field(
            "parent_run_id",
            "str",
            "The run that delegated this one; empty for the main agent's own runs.",
        ),
        field("tool_name", "str", "The tool's name."),
        field("friendly_name", "str", "The tool's name as the person sees it."),
        field("args_summary", "str", "The arguments, in one line."),
    ),
    typedef(
        "ToolResult",
        "A tool call finished.",
        field("session_id", "str", "The session the call was made in."),
        field("run_id", "str", "The run that made it."),
        field(
            "parent_run_id",
            "str",
            "The run that delegated this one; empty for the main agent's own runs.",
        ),
        field("summary", "str", "What the call did, in one line."),
        field("is_error", "bool", "Whether the call failed."),
        field("is_rejected", "bool", "Whether the person refused it."),
    ),
    typedef(
        "ToolFailure",
        "A tool call failed.",
        field("session_id", "str", "The session the call was made in."),
        field("run_id", "str", "The run that made it."),
        field(
            "parent_run_id",
            "str",
            "The run that delegated this one; empty for the main agent's own runs.",
        ),
        field("error", "str", "Why it failed."),
    ),
    typedef(
        "ModelUsage",
        "One model call's tokens.",
        field("session_id", "str", "The session the model call was made in."),
        field("run_id", "str", "The run the call belongs to."),
        field(
            "parent_run_id",
            "str",
            "The run that delegated this one; empty for the main agent's own runs.",
        ),
        field("input_tokens", "int", "Tokens the model read."),
        field("output_tokens", "int", "Tokens the model wrote."),
    ),
    typedef(
        "Typing",
        "Someone's draft in a session, live.",
        field("session_id", "str", "The session the draft is in."),
        field("text", "str", "The whole draft so far; empty when it was sent or cleared."),
        field(
            "window",
            "str | None",
            "The window the draft is written in; `None` when it is not known.",
            optional=True,
        ),
    ),
    typedef(
        "Status",
        "A session's status line.",
        field("session_id", "str", "The session the status line belongs to."),
        field("model", "str", "The model in use."),
        field("model_configured", "bool", "False when runs would reach no model."),
        field("permission_mode", "str", "What the agent may do without asking."),
        field("input_tokens", "int", "Tokens read into the session."),
        field("output_tokens", "int", "Tokens written out of it."),
        field("context_tokens", "int", "Tokens the context holds now."),
        field("max_context", "int", "Tokens the context may hold."),
    ),
    typedef(
        "Notice",
        "An info or error line in a session.",
        field("session_id", "str", "The session the line was written in."),
        field("text", "str", "The line itself."),
    ),
    typedef(
        "ContextUsage",
        "How full the context is, and with what.",
        field("tokens", "int", "Tokens the context holds now."),
        field("max", "int", "Tokens the context may hold."),
        field("breakdown", "json", "What fills the context, as the backend counts it."),
    ),
    typedef(
        "Sentiment",
        "Laya read the person's message as pleased or displeased with igni.",
        field("session_id", "str", "The session the judged message is in."),
        field("sentiment", "str", "`positive` or `negative`."),
        field("confidence", "float", "How sure Laya is, from 0 to 1."),
        field("message_run_id", "str | None", "The run the judged message started.", optional=True),
        field(
            "reply_run_id",
            "str | None",
            "The run whose reply the message reacts to.",
            optional=True,
        ),
        field("aspects", "SentimentAspects", "Every question Laya answered about the message."),
    ),
    typedef(
        "LabelProbability",
        "One label of a question Laya answered, and its probability.",
        field("label", "str", "The option, level, or `yes` / `no`."),
        field("probability", "float", "From 0 to 1."),
    ),
    typedef(
        "SentimentAspect",
        "The label Laya chose, and every label's probability.",
        field("answer", "str", "The label Laya chose."),
        field("probabilities", "list[LabelProbability]", "In the question's order."),
    ),
    typedef(
        "SentimentAspects",
        "What Laya read in the message besides the verdict.",
        field("feeling", "SentimentAspect", "`positive`, `negative` or `neutral`."),
        field("gesture", "SentimentAspect", "`gratitude`, `compliment`, `insult` or `neither`."),
        field("negative_reason", "SentimentAspect", "What displeased the person."),
        field("positive_reason", "SentimentAspect", "What pleased the person."),
        field("repeat", "SentimentAspect", "Whether the same problem happened again."),
        field("redo_requested", "SentimentAspect", "Whether the person asks to redo or undo."),
        field("task_done", "SentimentAspect", "Whether the person says the task is done."),
        field("intensity", "SentimentAspect", "`none`, `mild`, `strong` or `angry`."),
    ),
    typedef(
        "FileEdited",
        "The agent wrote a file.",
        field("session_id", "str", "The session the file was written in."),
        field("path", "str", "Relative to the project; only within the workspace grant."),
    ),
    typedef(
        "AgentEvent",
        "Progress of a sub-agent or a team, as the transcript shows it.",
        field("session_id", "str", "The session the event is in."),
        field("kind", "str", "What happened, in the host's word for it."),
        field("payload", "json", "What it carried."),
    ),
    typedef(
        "Retry",
        "A network call being retried, and whether it recovered.",
        field("session_id", "str", "The session the call was made in."),
        field("kind", "str", "`attempt` or `succeeded`."),
        field("payload", "json", "What the call was, and how it went."),
    ),
    typedef(
        "View",
        "A json-render block in the transcript.",
        field("view_id", "str", "The view's id: what `replace` names."),
        field("session_id", "str", "The session the view is in."),
        field("title", "str", "The title above it."),
        field("spec", "json", "A json-render spec: `{root, elements}`."),
        field("source", "str", "`visualizer`, or the extension that appended it."),
    ),
    typedef(
        "ViewAction",
        "The person used a control inside a view.",
        field("session_id", "str", "The session the view is in."),
        field("action", "str", "The control's name."),
        field("params", "json", "What the control carried."),
    ),
    typedef(
        "Plan",
        "The plan the agent proposed in plan mode.",
        field("latest", "str", "The plan as it stands now."),
        field("history", "list[str]", "The plans before it, oldest first."),
        field("tasks", "list[TodoItem]", "The todo list the plan carries."),
        field("state", "str", "`pending`, or empty when there is none."),
    ),
    typedef(
        "PlanChange",
        "A plan was submitted or decided.",
        field("session_id", "str", "The session the plan belongs to."),
        field("kind", "str", "`submitted` or `decided`."),
        field("payload", "json", "What the plan change carried."),
    ),
    typedef(
        "TaskEvent",
        "A sub-agent task created or updated.",
        field("session_id", "str", "The session the task belongs to."),
        field("task_id", "str", "The task's id."),
        field("title", "str", "What the task is, in a few words."),
        field("assignee", "str", "The name of the member doing it; empty when unassigned."),
        field(
            "status",
            "str",
            "The task's status: `pending`, `running`, `completed`, `failed` or `cancelled`. Other values may appear; treat them as unknown.",
        ),
    ),
    typedef(
        "TaskIteration",
        "A task loop's iteration count.",
        field("session_id", "str", "The session the loop is in."),
        field("iteration", "int", "The number of the round now under way."),
        field("max_iterations", "int", "The most rounds the run will take."),
    ),
    typedef(
        "TaskSnapshot",
        "Every task, as it now stands.",
        field("session_id", "str", "The session the tasks belong to."),
        field("tasks", "list[json]", "Every task, as the host holds it."),
    ),
    typedef(
        "Todos",
        "The agent's todo list.",
        field("session_id", "str", "The session the list belongs to."),
        field("todos", "list[TodoItem]", "The todo list, as it stands."),
    ),
    typedef(
        "LoopStatus",
        "`/loop`, as it stands.",
        field("active", "bool", "Whether the loop is running."),
        field("paused", "bool", "Whether it waits for the person."),
        field("prompt", "str", "The prompt it repeats."),
        field("iteration_index", "int", "How many iterations it has taken."),
        field("iterations_remaining", "int", "How many it may still take."),
        field("cap_explicit", "bool", "Whether the cap was asked for."),
        field(
            "announced_total",
            "int | None",
            "How many iterations were announced, when it is known.",
        ),
    ),
    typedef(
        "CommandOutcome",
        "What a slash command answered.",
        field("kind", "str", "What the command answered: `info`, `error`, or a kind of its own."),
        field("content", "str", "The answer, as text."),
        field("display_content", "str", "The answer, as it is shown."),
    ),
    typedef(
        "CollectionChange",
        "Something in a collection changed; read it again.",
        field("what", "str", "What happened: `connected`, `installed`, `event`, …"),
        field("name", "str | None", "Which item, when there is one.", optional=True),
        field("payload", "json", "The host's report of it.", optional=True),
    ),
    typedef(
        "WorkflowRun",
        "A workflow started.",
        field("workflow_run_id", "str", "The run's id."),
        field("name", "str", "The workflow's name."),
    ),
    typedef(
        "SchedulerEvent",
        "A scheduled task started, finished or changed.",
        field("kind", "str", "What happened: `started`, `completed` or `failed`."),
        field("task_id", "str", "The scheduled task's id."),
        field("description", "str", "What the task does, as it was scheduled."),
        field(
            "result",
            "str",
            "The task's output when it finished, or the error when it failed; empty when it started.",
        ),
    ),
    typedef(
        "ProcessEvent",
        "A background shell started, printed, or exited.",
        field("kind", "str", "`started`, `line`, `exited` or `done`."),
        field("payload", "json", "What happened, as the host reports it."),
    ),
    typedef(
        "FileBytes",
        "A file's bytes, for showing an image or a PDF.",
        field("path", "str", "The file, as it was resolved."),
        field("data", "str", "Its bytes, base64-encoded; empty when `error` is set."),
        field("size", "int", "Its size in bytes."),
        field("media_type", "str", "What kind of file it is, e.g. `image/png`."),
        field("error", "str", "Why it could not be read; empty when it was."),
    ),
    typedef(
        "Head",
        "The project's git HEAD.",
        field("commit_sha", "str", "The commit HEAD points at."),
        field("branch", "str", "The branch checked out; empty when HEAD is detached."),
    ),
    typedef(
        "FilesChanged",
        "Files git sees as changed, within the extension's workspace grant.",
        field("paths", "list[str]", "The paths, relative to the project."),
        field("truncated", "bool", "The list was capped: rescan rather than trust it."),
    ),
    typedef(
        "ModelChange",
        "The model in use changed.",
        field("current", "str", "The model in use now."),
    ),
    typedef(
        "CompletionDelta",
        "The next piece of a `models.complete` answer, as the model writes it.",
        field("request_id", "str", "The `request_id` the call was made with."),
        field("text", "str", "What the model wrote since the last piece."),
    ),
    typedef(
        "ExtensionInfo",
        "An installed extension.",
        field("id", "str", "Its manifest id."),
        field("name", "str", "Its name, as the person sees it."),
        field("version", "str", "Its version."),
        field("state", "str", "`PREPARING`, `READY`, `FAILED` or `DISABLED`."),
        field("reason", "str", "Why it is not READY, and what to do."),
        field(
            "web_url",
            "str | None",
            "Its home on the web — its service's URL, which is the service's "
            "`client_uri` — when one is known.",
            optional=True,
        ),
        field(
            "switched_off",
            "list[Withheld]",
            "What it does not get: a collision with an extension higher in the super "
            "admin's priority order (the reason begins `lower priority than <extension>`), "
            "or an override whose text lacks the sections its manifest declares.",
        ),
        field(
            "dropped",
            "list[Withheld]",
            "Its prompt edits that land nowhere: another extension overrides that "
            "prompt, and its override has no section the edit names.",
        ),
        field(
            "faulty",
            "str",
            "Why it is faulty — its calls timed out or crashed three times in a row, "
            "so igni restarted it and does not wait on its hooks — or empty while it "
            "answers. The first answer after the restart clears it.",
        ),
    ),
    typedef(
        "Withheld",
        "One thing an extension declared and does not get, and why.",
        field(
            "claim",
            "str",
            "`prompt:main`, `prompt:main#workflow`, `prompt:agent:explorer+notes`, "
            "`command:/review`, `anchor:NAME`.",
        ),
        field("reason", "str", "Why it does not get it."),
    ),
    typedef(
        "ExtensionStateChange",
        "An extension's health moved.",
        field("extension_id", "str", "The extension whose health moved."),
        field("state", "str", "Its state now."),
        field("reason", "str", "Why it is not READY, and what to do."),
    ),
    typedef(
        "PermissionModeChange",
        "The session's permission mode changed.",
        field("mode", "str", "The mode now in force."),
        field(
            "previous",
            "str | None",
            "The mode before this one; `None` when the push named none.",
            optional=True,
        ),
    ),
    typedef(
        "Account",
        "Who is signed in to igni, without any credential.",
        field("signed_in", "bool", "Whether anyone is signed in."),
        field("email", "str", "Their email address; empty when nobody is signed in."),
        field("name", "str", "Their name; empty when nobody is signed in."),
        field("org", "str", "The organisation they belong to; empty when nobody is signed in."),
    ),
    typedef(
        "NotificationTarget",
        "Where opening a notification goes: one of an extension's pages.",
        field("page", "str", "The id of the extension's page to open."),
        field(
            "params",
            "dict[str, str]",
            "The parameters to open the page with. Always strings: a number or a flag is given as its JSON text.",
            optional=True,
        ),
    ),
    typedef(
        "NotificationEntry",
        "One notification, from igni server or from an extension on this machine.",
        field("id", "str", "The notification's id."),
        field("origin", "str", "`server` or `local`."),
        field("source", "str", "The extension it belongs to."),
        field("kind", "str", "The extension's word for what happened."),
        field("title", "str", "Its first line."),
        field("body", "str", "Its second line; empty when it has none."),
        field("actor", "str", "Who caused it; empty when nobody did."),
        field(
            "target",
            "NotificationTarget | None",
            "Where opening it goes; `None` when it goes nowhere.",
            optional=True,
        ),
        field("created_at", "str | None", "ISO 8601.", optional=True),
        field("read", "bool", "Whether the person has read it."),
    ),
    typedef(
        "NotificationCounts",
        "Unread notifications, in all and per extension.",
        field("unread", "int", "Unread notifications in all."),
        field(
            "by_source",
            "dict[str, int]",
            "Unread notifications per extension id; an extension with none is left out.",
        ),
    ),
    typedef(
        "LocalNotification",
        "Something to tell the person at this machine. It never leaves it.",
        field("kind", "str", "The extension's word for what happened."),
        field("title", "str", "Its first line."),
        field("body", "str", "One line.", optional=True),
        field("target", "NotificationTarget", "One of this extension's pages."),
        field("event_key", "str", "The same event is shown once, however often it is sent."),
    ),
    typedef(
        "SettingsChange",
        "An extension's settings, as now configured.",
        field("values", "dict[str, json]", "Every setting and its value."),
    ),
    typedef(
        "DecisionQuestion",
        "One typed question about a context. It quotes the context's fields by name in "
        "backticks, as in: Is `diff` only a refactor?",
        field("id", "str", "Its name in the answers: a lowercase name."),
        field(
            "kind",
            "str",
            "`choice` (one of `options`), `score` (one of `levels`, lowest first) or `noul` "
            "(yes or no — Laya's name for it).",
        ),
        field("question", "str", "The question, up to 500 characters."),
        field(
            "options",
            "dict[str, str] | None",
            "`choice` only: 2–20 labels, each to what it means (empty when the label says it).",
            optional=True,
        ),
        field(
            "levels",
            "list[str] | None",
            "`score` only: 2–10 level labels, lowest first.",
            optional=True,
        ),
    ),
    typedef(
        "DecisionAnswer",
        "One question's answer, with the probabilities it came from.",
        field("kind", "str", "The question's kind: `choice`, `score` or `noul`."),
        field("answer", "str", "The option chosen, the level reached, or `yes` / `no`."),
        field("confidence", "float", "The probability of that answer."),
        field(
            "probabilities",
            "dict[str, float]",
            "Every option's, level's, or `yes` and `no`'s probability.",
        ),
        field(
            "score",
            "float | None",
            "`score` only: the expected level, 0 the lowest.",
            optional=True,
        ),
    ),
    typedef(
        "Decision",
        "Every question's answer about one context.",
        field("answers", "dict[str, DecisionAnswer]", "By question id."),
        field("model", "str", "The Laya checkpoint that answered: `english` or `multilingual`."),
    ),
    typedef(
        "ModelRegistry",
        "Every model igni knows: the default, the ceiling, and the rows.",
        field("default", "str", "The model used unless another is chosen."),
        field("max_context_window", "int", "The largest context window any model has."),
        field("registry", "dict[str, ModelEntry]", "The rows, by model id."),
    ),
    typedef(
        "ModelEntry",
        "One model in the registry — and never its credential: only whether it has a key.",
        field("model_id", "str", "The model's id."),
        field("provider", "str", "Who serves it."),
        field("url", "str | None", "The endpoint, when the provider names one."),
        field(
            "has_api_key",
            "bool",
            "Whether the entry says where its key comes from. Never the key, "
            "never the environment variable, never the command.",
        ),
        field("temperature", "float | None", "Its temperature, when the entry sets one."),
        field("max_tokens", "int | None", "The most tokens it may write, when the entry sets one."),
        field("timeout", "int", "Seconds before a request to it is given up on."),
        field("vision", "bool", "Whether it reads images."),
        field(
            "context_window",
            "int | None",
            "The tokens of context it holds, when the entry sets one.",
        ),
        field("thinking", "dict[str, json] | None", "How it is asked to think."),
        field("effort", "str | None", "How hard it is asked to think, when the entry sets one."),
        field("prompt_caching", "bool", "Whether it caches its prompt."),
        field("source", "str", "Where the entry came from: `cloud` or the local configuration."),
    ),
    typedef(
        "McpServer",
        "One MCP server: its name, and whether it is connected.",
        field("name", "str", "The server's name."),
        field("connected", "bool", "Whether it is connected now."),
    ),
    typedef(
        "McpServerDetails",
        "One MCP server and what it carries.",
        field("name", "str", "The server's name, as configured."),
        field("connected", "bool", "Whether igni is connected to it now."),
        field(
            "transport",
            "str",
            "How igni talks to it, e.g. `stdio` or `sse`; `unknown` if it has no config.",
        ),
        field("tool_names", "list[str]", "The tools it offers."),
        field("tool_descriptions", "dict[str, str]", "What each tool says it does."),
        field("tools_disabled", "list[str]", "The tools withheld from the agent."),
        field("resources", "list[McpResource]", "The resources it offers."),
        field("prompts", "list[McpPrompt]", "The prompts it offers."),
        field("error", "str", "Why it is not working, when it is not."),
        field("policy_blocked", "bool", "Whether the group's policy forbade it."),
    ),
    typedef(
        "McpResource",
        "One resource an MCP server offers.",
        field("uri", "str", "The resource's URI."),
        field("name", "str", "Its name."),
        field("description", "str", "What it is."),
        field("mime_type", "str", "Its media type."),
    ),
    typedef(
        "McpPrompt",
        "One prompt an MCP server offers.",
        field("name", "str", "The prompt's name."),
        field("description", "str", "What it does."),
        field("arguments", "list[str]", "The arguments it takes."),
    ),
    typedef(
        "McpInit",
        "What starting the MCP servers did.",
        field("connected", "list[str]", "The servers that are now connected."),
        field("failed", "dict[str, str]", "The servers that did not, and why."),
        field("rebuilt", "bool", "Whether the clients were rebuilt."),
        field(
            "skipped_reason",
            "str | None",
            "Why nothing was started, when nothing was: `already_initialized`, "
            "`no_configured_servers` or `no_clients_connected`.",
        ),
    ),
    typedef(
        "McpToolToggle",
        "One tool of one server, offered or withheld.",
        field("server", "str", "The server the tool belongs to."),
        field("tool", "str", "The tool's name."),
        field("enabled", "bool", "Whether it is offered to the agent."),
    ),
    typedef(
        "McpSessionHeaders",
        "The headers one session adds to a server's own: their names, never their values.",
        field("name", "str", "The server's name."),
        field("header_names", "list[str]", "The headers this session adds, by name."),
        field("connected", "bool", "Whether the server is connected now."),
        field("error", "str", "Why it did not reconnect with them; empty when it did."),
    ),
    typedef(
        "PluginInfo",
        "One installed plugin.",
        field("name", "str", "Plugin name from its manifest."),
        field("version", "str", "Version from the plugin's manifest. Empty when not given."),
        field("description", "str", "What the plugin does. Empty when not given."),
        field("source_root", "str", "Where it was installed from."),
        field("path", "str", "Where it lives on this machine."),
        field("enabled", "bool", "True when the plugin is active in this session."),
        field("has_skills", "bool", "True when the plugin bundles skills."),
        field("has_agents", "bool", "True when the plugin bundles agents."),
        field("has_hooks", "bool", "True when the plugin bundles hooks."),
        field("has_mcp", "bool", "True when the plugin bundles MCP server configurations."),
        field("has_tools", "bool", "True when the plugin bundles tools."),
        field("has_lsp", "bool", "True when the plugin bundles language-server configurations."),
        field("has_monitors", "bool", "True when the plugin bundles monitors."),
        field("managed", "bool", "Whether igni keeps it up to date itself."),
        field("pin", "str", "The version it is pinned to, when it is."),
    ),
    typedef(
        "Marketplace",
        "One marketplace of plugins.",
        field("name", "str", "The marketplace's name."),
        field("url", "str", "Where it is fetched from."),
        field("last_fetched", "str", "When it was last read."),
        field("plugins", "list[MarketplacePlugin]", "The plugins it offers."),
    ),
    typedef(
        "MarketplacePlugin",
        "One plugin a marketplace offers.",
        field("name", "str", "Plugin name; install it as `@<marketplace>/<name>`."),
        field(
            "source",
            "str",
            "Where the plugin is fetched from: a git URL, followed by `[<subdirectory>]` when the plugin lives in a subdirectory of that repository.",
        ),
        field("description", "str", "What the plugin does. Empty when not given."),
        field("version", "str", "Version listed in the catalog. Empty when not given."),
        field(
            "branch",
            "str",
            "Git branch to install from. Empty for the repository's default branch.",
        ),
    ),
    typedef(
        "PluginContents",
        "What a plugin carries.",
        field("name", "str", "The plugin's name."),
        field("root_path", "str", "Where it lives on this machine."),
        field("skills", "list[PluginSkill]", "Skills the plugin provides."),
        field("agents", "list[PluginAgent]", "Agents the plugin provides."),
        field("hooks", "list[PluginHook]", "Hooks the plugin registers, per event."),
        field("mcp_servers", "list[PluginMcpServer]", "MCP servers the plugin provides."),
        field("tools", "list[PluginTool]", "Custom tools the plugin provides."),
        field("readme", "str", "The plugin's README (Markdown); empty if it has none."),
        field("error", "str", "Why it could not be read, when it could not."),
        field("preview_source", "PluginPreviewSource | None", "Where it would come from."),
    ),
    typedef(
        "PluginSkill",
        "One skill a plugin carries.",
        field("name", "str", "The skill's name."),
        field("description", "str", "What the skill does; may be empty."),
    ),
    typedef(
        "PluginAgent",
        "One agent a plugin carries.",
        field("name", "str", "The agent's name."),
        field("description", "str", "What the agent does; may be empty."),
    ),
    typedef(
        "PluginHook",
        "One hook a plugin carries: the event, and how many it registers.",
        field("event", "str", "The hook event, e.g. `PreToolUse` or `Stop`."),
        field("count", "int", "Number of hook handlers the plugin registers for the event."),
    ),
    typedef(
        "PluginMcpServer",
        "One MCP server a plugin carries.",
        field("name", "str", "The server's name."),
        field("transport", "str", "How igni talks to the server, e.g. `stdio` or `sse`."),
        field("command", "str", "The command that starts it, for a `stdio` server."),
    ),
    typedef(
        "PluginTool",
        "One tool a plugin carries.",
        field("name", "str", "The tool's name."),
    ),
    typedef(
        "PluginPreviewSource",
        "Where a plugin would come from.",
        field("url", "str", "The plugin's git repository URL."),
        field(
            "subdir",
            "str",
            "Folder inside the repository that holds the plugin; empty for the root.",
        ),
    ),
    typedef(
        "HookEntry",
        "One hook igni has.",
        field("event", "str", "The event the hook runs on."),
        field("type", "str", "How it runs: `command`, `url` or another."),
        field("command", "str", "The command it runs; empty for a hook that runs none."),
        field("url", "str", "The URL it calls; empty for a hook that calls none."),
        field("matcher", "str", "What it matches, when it matches something."),
        field("timeout_ms", "int", "How long it may take, in milliseconds."),
        field("background", "bool", "Whether it runs without holding the turn up."),
        field(
            "header_names",
            "list[str]",
            "The names of the headers an `http` hook sends. Never their values, "
            "which may be credentials.",
        ),
    ),
    typedef(
        "PolicyPack",
        "The group's policy pack.",
        field("group_id", "str | None", "The group's id; `None` when no group is signed in."),
        field("group_name", "str | None", "The group's name; `None` when no group is signed in."),
        field("fetched_at", "str | None", "When the pack was last read; `None` when it never was."),
        field("entry_count", "int", "How many rules it holds."),
        field("default_model", "str | None", "The model it points every group at."),
    ),
    typedef(
        "PlanDecision",
        "What was decided about a plan.",
        field("run_id", "str", "The run the plan belonged to."),
        field("decision", "str", "`approved` or `dismissed`."),
        field("mode_status", "str", "What the plan mode says now."),
        field("ok", "bool", "Whether the decision went through."),
        field("error", "str | None", "Why it went wrong, when it did."),
    ),
    typedef(
        "TodoItem",
        "One item of the agent's todo list.",
        field("content", "str", "What is to be done, as an imperative."),
        field("status", "str", "`pending`, `in_progress` or `completed`."),
        field(
            "activeForm",
            "str",
            "What is shown while it is in progress — the gerund, e.g. `Running tests`.",
        ),
    ),
    typedef(
        "LoopAdvance",
        "One iteration of a loop, taken.",
        field("kind", "str", "`completed`, `safety_paused` or `step`."),
        field("completed", "bool", "True when `kind` is `completed`."),
        field(
            "total_iterations",
            "int",
            "Number of iterations the loop ran. Set only when `kind` is `completed`.",
        ),
        field("safety_cap_paused", "bool", "True when `kind` is `safety_paused`."),
        field(
            "prompt",
            "str",
            "Full text sent to the agent for this iteration, including igni's loop instructions. Set only when `kind` is `step`.",
        ),
        field(
            "display_prompt",
            "str",
            "The user's own prompt text, for showing in the chat. Set only when `kind` is `step`.",
        ),
        field(
            "iteration",
            "int",
            "1-based number of the iteration about to run (`step`), or the number reached when the loop paused (`safety_paused`).",
        ),
        field(
            "remaining", "int", "Iterations left after this one. Set only when `kind` is `step`."
        ),
        field("cap_explicit", "bool", "Whether the cap was asked for."),
        field("auto_extended", "bool", "Whether the cap was extended by itself."),
    ),
    typedef(
        "SlashCommand",
        "One slash command.",
        field("source", "str", "`builtin`, `markdown`, `skill` or `extension`."),
        field("name", "str", "With its slash: `/ctx`."),
        field("description", "str", "What it does, in one line."),
        field("argument_hint", "str", "What it takes, as a hint."),
        field(
            "owner",
            "str | None",
            "The extension that answers it, when an extension does.",
            optional=True,
        ),
    ),
    typedef(
        "SkillDefinition",
        "One skill, as the agent is given it.",
        field("name", "str", "The skill's name, as typed after `/`."),
        field("description", "str", "What the skill does, in one line."),
        field("prompt", "str", "Its body: what the agent is told to do."),
    ),
    typedef(
        "SkillDetails",
        "One skill, as the person sees it.",
        field("name", "str", "The skill's name, as typed after `/`."),
        field("description", "str", "What the skill does, in one line."),
        field("version", "str", "Its version; empty when it has none."),
        field("category", "str", "The group it is listed under."),
        field("argument_hint", "str", "What it takes, as a hint."),
        field("context", "str", "When the agent should reach for it."),
        field("agent", "str", "The agent it belongs to, when it has one."),
        field("user_invocable", "bool", "Whether the person may invoke it as `/name`."),
        field("body", "str", "Its body: what the agent is told to do."),
        field("source_dir", "str", "Where it lives on this machine."),
    ),
    typedef(
        "AgentInfo",
        "One agent.",
        field(
            "name",
            "str",
            "Agent name; plugin agents are prefixed with the plugin name (`plugin:agent`).",
        ),
        field("description", "str", "What the agent is for. Empty when not given."),
        field("tools", "list[str]", "The tools it may use."),
        field("model", "str", "Model the agent runs on. Empty to use the session's default model."),
        field("color", "str", "Display color declared for the agent. Empty when none."),
        field("can_orchestrate", "bool", "Whether it may run other agents."),
        field("mcp_servers", "list[str]", "The MCP servers it is given."),
        field("tags", "list[str]", "Free-form tags declared for the agent."),
        field(
            "system_prompt", "str", "The agent's system prompt (the body of its definition file)."
        ),
        field("source_path", "str", "Where it lives on this machine."),
        field("is_ephemeral", "bool", "Whether it was made for one task only."),
        field("unknown_tools", "list[str]", "The tools it names that do not exist."),
    ),
    typedef(
        "PromoteResult",
        "What became of an agent made for one task.",
        field("ok", "bool", "Whether the agent was kept."),
        field("name", "str", "The agent's name."),
        field("dest", "str", "Where it was kept, when it was."),
        field("reason", "str", "Why it was not, when it was not."),
    ),
    typedef(
        "DiscardResult",
        "What became of an agent made for one task, dropped.",
        field("ok", "bool", "Whether the agent was dropped."),
        field("name", "str", "The agent's name."),
        field("reason", "str", "Why it was not, when it was not."),
    ),
    typedef(
        "Workflow",
        "One workflow.",
        field("name", "str", "The workflow's name."),
        field("description", "str", "What it does."),
        field("whenToUse", "str", "When the agent should reach for it."),
        field("phases", "list[WorkflowPhase]", "The phases it runs through."),
        field(
            "secrets",
            "list[str] | None",
            "The only named secrets its runs get by default; null for all the VM holds.",
        ),
        field(
            "durable", "bool", "Whether igni keeps its runs' steps, to continue them after a stop."
        ),
        field("path", "str", "Where it lives on this machine."),
    ),
    typedef(
        "WorkflowPhase",
        "One phase of a workflow.",
        field("title", "str", "Short name of the phase."),
        field("detail", "str", "Longer explanation of what the phase does; may be empty."),
    ),
    typedef(
        "ScheduledTask",
        "One scheduled task.",
        field("id", "str", "Short identifier of the task (8 hex characters)."),
        field("description", "str", "What the agent is asked to do."),
        field("scheduled_at", "str", "ISO 8601 wall time in `time_zone`, when it is next due."),
        field("created_at", "str", "ISO 8601, when it was made."),
        field("status", "str", "`pending`, `running`, `completed`, `failed` or `cancelled`."),
        field("result", "str", "What it left behind, when it has run."),
        field("error", "str", "Why it failed, when it did."),
        field("recurrence", "str", "How it repeats, when it does."),
        field("series_id", "str", "The id every occurrence of a recurring task shares."),
        field(
            "permission_mode",
            "str",
            "How its runs treat approvals: `default` (Ask), `bypassPermissions` (Auto), "
            "`dontAsk` (Strict).",
        ),
        field("time_zone", "str", "The IANA zone `scheduled_at` is read in."),
        field("due_at", "str", "ISO 8601 in UTC, when it is next due."),
        field("workflow", "str", "The workflow it starts instead of a prompt; empty for a prompt."),
        field("workflow_args", "dict[str, json]", "The input the workflow is started with."),
        field("retries", "int", "How many times a failed run is tried again; at most 5."),
        field("attempt", "int", "0 for the task's own run; 1 and on for its retries."),
        field("retry_of", "str", "The run this occurrence tries again; empty if none."),
        field(
            "secrets",
            "list[str] | None",
            "The only named secrets its runs' shell commands get; null for all the VM holds.",
        ),
    ),
    typedef(
        "ProcessRow",
        "One background shell.",
        field("pid", "int", "Operating-system process id."),
        field("cmd", "str", "The command line that started the process."),
        field("elapsed_seconds", "float", "How long the process has run (or ran), in seconds."),
        field("is_running", "bool", "True while the process is still running."),
        field("exit_code", "int | None", "How it ended, when it has."),
    ),
    typedef(
        "ProcessTail",
        "A background shell's last lines.",
        field("pid", "int", "The process's id."),
        field("output", "str", "Its last lines."),
        field("is_running", "bool", "True while the process is still running."),
        field("exit_code", "int | None", "How it ended, when it has."),
    ),
    typedef(
        "ProcessStop",
        "What stopping a background shell did.",
        field("pid", "int", "The process's id."),
        field("killed", "bool", "Whether the process was killed."),
        field("message", "str", "What stopping it did."),
    ),
    typedef(
        "ShellResult",
        "What a command in the project printed.",
        field("output", "str", "What the command printed."),
        field("exit_code", "int", "How it ended."),
        field("pid", "int | None", "The process's id, once it started; `null` when it could not."),
        field(
            "backgrounded", "bool", "`true` when the command is still running, in the background."
        ),
    ),
)

# ── Objects ───────────────────────────────────────────────────────

_SESSION_MOVED = "sessions.current_changed"

OBJECTS = (
    ObjectSpec(
        path="",
        doc="The root. `changed` reports every change anywhere in the model, for an "
        "extension that wants to see all of it; each delivery needs the grant of the "
        "member that changed.",
        permission=None,
        signals=(
            signal(
                "changed",
                "Change",
                "Anything changed. Carries the member's path and its new value.",
            ),
        ),
        methods=(
            method(
                "decide",
                "Ask igni's local decision model (Laya) typed questions about a context, in one "
                "pass on this machine. `context` is named text fields — at most 8, 6,000 "
                "characters in all — that the questions quote in backticks; `questions` are 1–16 "
                "`DecisionQuestion`s. A context the model would have to cut is refused "
                "(`invalid`), never answered from part of it; a model that cannot be loaded "
                "answers `unavailable`. Zero-shot accuracy is modest: measure it on your own "
                "data before acting on an answer, and use the probabilities, not just the "
                "answer.",
                param("context", "dict[str, str]", "Named text fields."),
                param(
                    "questions",
                    "list[DecisionQuestion]",
                    "The questions to answer: 1–16 `DecisionQuestion`s.",
                ),
                result="Decision",
                permission="decide",
            ),
            method(
                "decide_batch",
                "`decide` for up to 16 contexts at once, sharing forward passes. One decision "
                "per context, in order.",
                param(
                    "contexts",
                    "list[dict[str, str]]",
                    "The contexts to answer in: at most 16, each a set of named text fields.",
                ),
                param(
                    "questions",
                    "list[DecisionQuestion]",
                    "The questions to answer about every context: 1–16 `DecisionQuestion`s.",
                ),
                result="list[Decision]",
                permission="decide",
            ),
        ),
    ),
    ObjectSpec(
        path="app",
        doc="igni itself: how it presents things, which version, whether it is connected.",
        permission="app",
        properties=(
            prop(
                "display",
                "Display",
                "Theme, verbosity, output style.",
                changed_by=["display_changed"],
            ),
            prop("version", "str", "The igni version running.", constant=True),
            prop(
                "update_available",
                "UpdateInfo | None",
                "A newer igni, as last checked; `None` when there is none or it was not "
                "checked yet.",
                changed_by=["update_changed"],
            ),
            prop(
                "connection",
                "Connection",
                "Model and server reachability.",
                changed_by=["connection_changed"],
            ),
            prop(
                "activity",
                "Activity",
                "Running, waiting on a person, or idle — what decides whether igni's "
                "process may be suspended.",
                changed_by=["activity_changed"],
            ),
        ),
        signals=(
            signal("display_changed", "Display", "Verbosity or output style changed."),
            signal("connection_changed", "Connection", "The connection changed."),
            signal("update_changed", "UpdateInfo | None", "An update check answered."),
            signal("activity_changed", "Activity", "igni started or stopped doing something."),
        ),
        methods=(
            method(
                "set_verbose",
                "Show or hide routing detail.",
                param("on", "bool", "True to show routing detail, false to hide it."),
                result="Display",
            ),
            method(
                "set_output_style",
                "Switch the output style, as `/output-style <name>` does.",
                param(
                    "name", "str", "The style's name, as `app.display.output_styles` lists them."
                ),
                result="Display",
            ),
            method(
                "check_for_update",
                "Ask whether a newer igni exists: `None` when none does. A check that could "
                "not reach an answer (offline, an HTTP error, an unreadable reply) is refused "
                "(`refused`) rather than answered `None`.",
                result="UpdateInfo | None",
            ),
            method(
                "open_external",
                "Open an https link in the person's browser, the way igni opens every link "
                "outside it. The window asked about opens it: a page's own, else the active "
                "one. Anything but an absolute `https://` URL with a host and no credentials "
                "in it is refused (`invalid`).",
                param("url", "str", "The link: `https://` only."),
                permission="links",
            ),
        ),
    ),
    ObjectSpec(
        path="app.state",
        doc="Key–value state of the extension's own, kept by the host across restarts. "
        "An extension sees only its own keys.",
        permission=None,
        properties=(
            prop("values", "dict[str, str]", "Every key and value.", changed_by=["changed"]),
        ),
        signals=(signal("changed", "StateChange", "A key was set or deleted."),),
        methods=(
            method(
                "get",
                "One value, or `None`.",
                param("key", "str", "The key to read."),
                result="str | None",
            ),
            method(
                "set",
                "Store one value.",
                param("key", "str", "The key to store under."),
                param("value", "str", "The value to store."),
            ),
            method("delete", "Remove one key.", param("key", "str", "The key to remove.")),
        ),
    ),
    ObjectSpec(
        path="windows",
        doc="Every open igni window. Address one window's UI with `host.windows.ui(id)`.",
        permission="ui",
        properties=(
            prop(
                "list",
                "list[WindowInfo]",
                "Every window connected now.",
                changed_by=["opened", "closed", "focus_changed"],
            ),
            prop(
                "focused",
                "str | None",
                "The window the person is using — the one with focus; `None` when igni "
                "is in the background.",
                changed_by=["focus_changed"],
            ),
        ),
        signals=(
            signal("opened", "WindowInfo", "A window connected."),
            signal("closed", "WindowInfo", "A window went away."),
            signal(
                "focus_changed",
                "WindowInfo",
                "A window took focus or lost it; `focused` says which.",
            ),
        ),
    ),
    ObjectSpec(
        path="ui",
        doc="What a window shows — the model its views bind to. `host.ui` is the "
        "active window, the one the person last used; `host.windows.ui(id)` any "
        "window. igni's own views write here too, by the same path, so every change "
        "below is a signal whoever made it.",
        permission="ui",
        per_window=True,
        properties=(
            prop(
                "route",
                "list[Page]",
                "The page stack; empty when the chat is showing. Writable: setting it navigates.",
                changed_by=["navigated"],
                writable=True,
            ),
            prop(
                "panel",
                "Panel | None",
                "The panel open over the chat. Writable: setting it opens one, `None` closes it.",
                changed_by=["panel_changed"],
                writable=True,
            ),
            prop(
                "sidebar",
                "Sidebar",
                "The sidebar. Writable.",
                changed_by=["sidebar_changed"],
                writable=True,
            ),
            prop(
                "preview",
                "Preview | None",
                "The file previewed. Writable: `None` closes it.",
                changed_by=["preview_changed"],
                writable=True,
            ),
            prop(
                "selection",
                "SelectionState",
                "What is selected. Writable.",
                changed_by=["selection_changed"],
                writable=True,
            ),
            prop(
                "composer",
                "Composer",
                "The composer: draft, the files it refers to, its mode. Writable.",
                changed_by=["composer_changed"],
                writable=True,
            ),
            prop(
                "toasts",
                "list[Toast]",
                "Toasts on screen, oldest first.",
                changed_by=["toast_shown", "toast_dismissed"],
            ),
            prop(
                "dialog",
                "Dialog | None",
                "The open dialog.",
                changed_by=["dialog_opened", "dialog_closed"],
            ),
            prop("scroll", "Scroll", "Where the transcript is.", changed_by=["scrolled"]),
            prop(
                "workspace",
                "Workspace",
                "The dock's files and terminal tab for the session shown. Writable.",
                changed_by=["workspace_changed"],
                writable=True,
            ),
        ),
        signals=(
            signal("navigated", "Route", "The page stack changed."),
            signal("panel_changed", "PanelChange", "A panel opened or closed."),
            signal("sidebar_changed", "SidebarChange", "The sidebar changed."),
            signal("preview_changed", "PreviewChange", "The preview opened, changed or closed."),
            signal("selection_changed", "SelectionChange", "The selection changed."),
            signal("composer_changed", "ComposerChange", "The draft changed."),
            signal("toast_shown", "ToastChange", "A toast appeared."),
            signal("toast_dismissed", "ToastChange", "A toast went away."),
            signal("dialog_opened", "DialogChange", "A dialog opened."),
            signal("dialog_closed", "DialogChange", "A dialog closed, with the answer."),
            signal(
                "scrolled",
                "Scroll",
                "The transcript came to rest somewhere else, or started or stopped "
                "following the newest message.",
            ),
            signal(
                "workspace_changed",
                "WorkspaceChange",
                "The workspace changed, or the window showed another session's.",
            ),
        ),
        methods=(
            method(
                "navigate",
                "Open a page at the top of the stack, as a header link does.",
                param("page", "str", "A page kind: `plugins`, `extensions`, an extension's page."),
                param("params", "dict[str, str]", "The page's parameters.", optional=True),
                result="list[Page]",
            ),
            method(
                "back", "Go back one level; at the root, back to the chat.", result="list[Page]"
            ),
            method(
                "open_panel",
                "Open a panel over the chat, closing the one that was open.",
                param("kind", "str", "`notifications`, `search`, `login` or `dir-picker`."),
                param(
                    "params",
                    "dict[str, json]",
                    "The panel's own parameters: what it shows, in the panel's own shape.",
                    optional=True,
                ),
                result="Panel",
            ),
            method("close_panel", "Close the panel."),
            method(
                "set_sidebar",
                "Open or close the sidebar, and size it or bring a section into view.",
                param("open", "bool", "True to open the sidebar, false to close it."),
                param("width", "int", "In pixels, 180 to 600.", optional=True),
                param("section", "str", "`links` or `sessions`.", optional=True),
                result="Sidebar",
            ),
            method(
                "open_preview",
                "Preview a file of the project. (`preview` is the property.)",
                param("path", "str", "The file to preview, relative to the project."),
                result="Preview",
            ),
            method("close_preview", "Close the preview."),
            method(
                "select",
                "Select a message, text or file. The parts left out are cleared.",
                param(
                    "selection",
                    "SelectionState",
                    "What to select: a message, a piece of text or a file.",
                ),
                result="SelectionState",
            ),
            method(
                "set_composer",
                "Replace the draft.",
                param("text", "str", "The whole draft to write."),
                param(
                    "attachments",
                    "list[str]",
                    "Files to refer to: each becomes an `@path` the draft does not already have.",
                    optional=True,
                ),
                param(
                    "mode",
                    "str",
                    "`chat`, `command` or `shell`; unchanged if left out.",
                    optional=True,
                ),
                result="Composer",
            ),
            method(
                "toast",
                "Show a transient message, labelled as this extension's.",
                param("text", "str", "The toast's first line."),
                param(
                    "kind", "str", "`info` (default), `success`, `warning`, `error`.", optional=True
                ),
                param("body", "str", "A second line.", optional=True),
                param("target", "Page", "Where clicking it goes.", optional=True),
                result="Toast",
            ),
            method(
                "dismiss_toast",
                "Take one of this extension's toasts away.",
                param("toast_id", "str", "The toast to take away, by its id."),
            ),
            method(
                "show_dialog",
                "Show a dialog and wait for the person's answer. `spec` is "
                "`{title, body, buttons: [{id, label, primary}], input: {label, "
                "placeholder, value}}` — `buttons` defaults to one OK, `input` is "
                "optional. Answers `{button, value}`, or `None` when the dialog was "
                "dismissed, or replaced by another. (`dialog` is the property.)",
                param(
                    "spec",
                    "json",
                    "What the dialog shows: `{title, body, buttons: [{id, label, primary}], input: {label, placeholder, value}}`.",
                ),
                result="json",
            ),
            method(
                "scroll_to",
                "Scroll the transcript to a message, by its run; `bottom` for the newest.",
                param(
                    "message_id",
                    "str",
                    "The message to scroll to, by its run; `bottom` for the newest.",
                ),
                result="Scroll",
            ),
        ),
    ),
    ObjectSpec(
        path="sessions",
        doc="The sessions of this project, and which one the active window shows. "
        "Reach any session's chat, without showing it, with `host.sessions.chat(id)`.",
        permission="sessions",
        properties=(
            prop(
                "list",
                "list[SessionInfo]",
                "Every session, newest first.",
                changed_by=["listed", "cleared", "named"],
            ),
            prop(
                "current",
                "str",
                "The session the active window shows. Writable: setting it switches, "
                "and is refused where the person's switch would be.",
                changed_by=["current_changed"],
                writable=True,
            ),
            prop(
                "states",
                "list[SessionState]",
                "The chats that are running, waiting on the person, or have a finished run "
                "the person has not seen. A chat not listed is idle and read.",
                changed_by=["states_changed"],
            ),
        ),
        signals=(
            signal(
                "current_changed",
                "SessionChange",
                "A window moved to another session.",
                wire=HostTopic.SESSION_SWITCHED,
            ),
            signal("listed", "SessionList", "The session list was read."),
            signal("cleared", "SessionCleared", "`/clear` renewed a session."),
            signal("named", "SessionNamed", "A session got its name."),
            signal(
                "states_changed",
                "SessionStates",
                "A chat started or finished a run, began or stopped waiting, or was seen.",
            ),
        ),
        methods=(
            method(
                "open",
                "Show a session in the active window.",
                param("session_id", "str", "The session to show."),
                result="SessionChange",
            ),
            method(
                "create",
                "Start a new session, in a folder or in this project. It moves no window "
                "unless `focus` is true: reach it with `host.sessions.chat(session_id)`. "
                "A `title` names it at once, kept as a service's chat title is, so no "
                "auto-name replaces it.",
                param(
                    "project_dir",
                    "str",
                    "The folder it works in; empty for this project.",
                    optional=True,
                ),
                param("title", "str", "Its name in the session list.", optional=True),
                param(
                    "focus",
                    "bool",
                    "Show it in the caller's window — a page's own, else the active one. "
                    "False by default.",
                    optional=True,
                ),
                result="SessionAttached",
            ),
            method(
                "attach",
                "Make sure a session is live, without showing it.",
                param("session_id", "str", "The session to make live."),
                param(
                    "project_dir",
                    "str",
                    "The folder it works in; empty for this project.",
                    optional=True,
                ),
                result="SessionAttached",
            ),
            method(
                "mark_seen",
                "Mark a chat seen, so its finished runs are no longer unread — for the "
                "person, in every window.",
                param("session_id", "str", "The session to mark seen."),
                result="SessionStates",
            ),
        ),
    ),
    ObjectSpec(
        path="chat",
        doc="The conversation in the current session. Signals carry the session they "
        "happened in, and arrive for every live session. `host.sessions.chat(id)` is the "
        "same object for any session of this project, without showing it: its properties "
        "read that session, and `post`, `queue`, `append` and `replace` write there "
        "(with `sessions.post` as well). A message posted there starts a run, or waits "
        "for the run already going there — never answering an approval. Its other "
        "methods act only on the session on screen.",
        permission="chat.read",
        per_session=True,
        properties=(
            prop("session_id", "str", "The current session.", changed_by=[_SESSION_MOVED]),
            prop(
                "messages",
                "list[json]",
                "The transcript, turn by turn.",
                changed_by=["message_added", "run_completed", "history_changed"],
            ),
            prop(
                "pending",
                "list[json]",
                "Messages waiting for a turn.",
                changed_by=["message_added", "run_started"],
            ),
            prop(
                "processing",
                "bool",
                "Whether a run is going.",
                changed_by=["run_started", "streaming_done", "run_error"],
            ),
            prop("status", "Status", "The status line.", changed_by=["status_changed"]),
            prop("timeout", "int", "Seconds a run may take.", changed_by=[_SESSION_MOVED]),
            prop(
                "interrupted_runs",
                "list[json]",
                "Runs that stopped part-way.",
                changed_by=["run_error", "run_started", "history_changed"],
            ),
            prop(
                "context",
                "ContextUsage",
                "Token counts and what fills them.",
                changed_by=["status_changed"],
            ),
        ),
        signals=(
            signal(
                "message_added",
                "ChatMessage",
                "A message was posted — by the person, an extension, or an extension's "
                "service (`from_service`).",
            ),
            signal("content_delta", "ContentDelta", "The agent's answer, streaming."),
            signal("reasoning_started", "RunRef", "The agent started thinking."),
            signal("run_started", "RunStart", "A run started."),
            signal("run_completed", "Run", "A run finished, with the files it changed."),
            signal("run_error", "RunFailure", "A run stopped with an error."),
            signal("run_paused", "RunPause", "A run is waiting for approvals."),
            signal("streaming_done", "RunRef", "The answer finished streaming."),
            signal("typing", "Typing", "Somebody's draft, live."),
            signal("status_changed", "Status", "The status line changed."),
            signal("info", "Notice", "An info line."),
            signal("error", "Notice", "An error line."),
            signal("tool_started", "ToolCall", "The agent called a tool."),
            signal("tool_completed", "ToolResult", "A tool call finished."),
            signal("tool_error", "ToolFailure", "A tool call failed."),
            signal("model_completed", "ModelUsage", "A model call finished."),
            signal(
                "file_edited",
                "FileEdited",
                "The agent wrote a file.",
                permission="workspace",
                always=False,
            ),
            signal("agent_event", "AgentEvent", "A sub-agent or team moved on."),
            signal("retry", "Retry", "A network call is being retried."),
            signal("history_changed", "HistoryChange", "Turns were truncated or discarded."),
            signal("sentiment", "Sentiment", "The person was pleased or displeased with igni."),
        ),
        methods=(
            method(
                "post",
                "Post a message in the chat, labelled as this extension. The agent "
                "sees it and answers in the chat as usual. In a session that is not on "
                "screen it starts a run, or is queued for the run going there (working "
                "or waiting on an approval) — then without attachments. In the session "
                "on screen a run waiting on an approval ends with it, which refuses the "
                "approval, so there it needs `chat.approvals` too.",
                param("text", "str", "The message to post."),
                param("attachments", "dict[str, str]", "Path → content.", optional=True),
                permission="chat.post",
                elsewhere="sessions.post",
            ),
            method(
                "queue",
                "Post a message for the next turn, labelled as this extension.",
                param("text", "str", "The message to post on the next turn."),
                permission="chat.post",
                elsewhere="sessions.post",
            ),
            method(
                "append",
                "Show a json-render block in the transcript. Shown to the person, never "
                "sent to the model. Returns its id.",
                param("view", "json", "A json-render spec: `{root, elements}`."),
                param("title", "str", "The title above the block.", optional=True),
                result="str",
                permission="chat.append",
                elsewhere="sessions.post",
            ),
            method(
                "replace",
                "Replace a block this extension appended.",
                param("view_id", "str", "The block to replace, by the id `append` returned."),
                param("view", "json", "The json-render spec to show instead: `{root, elements}`."),
                param("title", "str", "The title above the block.", optional=True),
                permission="chat.append",
                elsewhere="sessions.post",
            ),
            method(
                "search",
                "Search the transcript.",
                param("query", "str", "The text to look for."),
                param("limit", "int", "At most this many; 50 by default.", optional=True),
                result="list[json]",
                elsewhere="chat.read",
            ),
            method(
                "search_all",
                "Search the transcripts of every session in the project.",
                param("query", "str", "The text to look for."),
                param("limit", "int", "At most this many in total; 50 by default.", optional=True),
                result="list[json]",
                elsewhere="chat.read",
            ),
            method(
                "cancel",
                "Stop the run. A run waiting on an approval is ended only with "
                "`chat.approvals` too: ending it refuses the approval. Either way the "
                "chat then gets an `info` saying the run was cancelled and its "
                "`streaming_done`.",
                permission="chat.control",
            ),
            method(
                "cancel_agent",
                "Stop one sub-agent's run.",
                param("run_id", "str", "The sub-agent's run to stop."),
                permission="chat.control",
            ),
            method(
                "truncate",
                "Remove a run and everything after it.",
                param("run_id", "str", "The run to remove, with everything after it."),
                result="json",
                permission="chat.control",
            ),
            method(
                "compact",
                "Compact the conversation if it needs it, as igni does after a run.",
                result="SessionCleared | None",
                permission="chat.control",
            ),
            method(
                "extract_learnings",
                "Have the agent note what a turn taught it.",
                param("user_msg", "str", "What the person said."),
                param("assistant_msg", "str", "What the agent answered."),
                permission="chat.control",
            ),
            method(
                "discard_interrupted",
                "Forget an interrupted run.",
                param("message_id", "str", "The interrupted run's message."),
                result="json",
                permission="chat.control",
            ),
            method(
                "discard_pending",
                "Forget a message whose run never finished.",
                param("message_id", "str", "The message whose run never finished."),
                result="json",
                permission="chat.control",
            ),
            method(
                "upload",
                "Upload an attachment for a later `post`.",
                param("filename", "str", "The name to file the attachment under."),
                param("content_base64", "str", "The file's bytes, base64-encoded."),
                result="json",
                permission="chat.post",
            ),
        ),
    ),
    ObjectSpec(
        path="chat.approvals",
        doc="The agent asking to act, and the answers. Through `host.sessions.chat(id)` "
        "`waiting` reads that session; an approval is answered only in the session on "
        "screen.",
        permission="chat.approvals",
        per_session=True,
        properties=(
            prop(
                "waiting",
                "list[Approval]",
                "Requests not yet answered.",
                changed_by=["requested", "resolved", "changed"],
            ),
        ),
        signals=(
            signal("requested", "Approval", "The agent asked."),
            signal("resolved", "ApprovalResolved", "Somebody answered."),
            signal("details", "ApprovalDetails", "The reason arrived."),
            signal(
                "changed",
                "ApprovalChange",
                "An approval appeared or went away, whoever answered and whenever — "
                "including after a restart. For an app following approvals through the API.",
            ),
        ),
        methods=(
            method(
                "answer",
                "Answer one request, as the person's dialog does.",
                param("requirement_id", "str", "The request to answer."),
                param("action", "str", "`confirm` or `reject`."),
                param("choice", "str", "`once`, `always` or `similar`.", optional=True),
                param(
                    "edited_args",
                    "dict[str, json]",
                    "With `confirm` and `once`, for an `editable` request: the arguments to run "
                    "the call with instead. Checked against the tool and the rules; a refused "
                    "edit answers nothing.",
                    optional=True,
                ),
            ),
            method(
                "answer_all",
                "Answer every request of a pause at once.",
                param(
                    "answers",
                    "list[ApprovalAnswer]",
                    "The answers, one per request, each naming its request.",
                ),
            ),
        ),
    ),
    ObjectSpec(
        path="chat.views",
        doc="json-render blocks in the transcript — the visualizer's and extensions'. "
        "Through `host.sessions.chat(id)` `list` reads that session; `dispatch` acts only "
        "in the session on screen.",
        permission="chat.append",
        per_session=True,
        properties=(
            prop("list", "list[View]", "The views in the current session.", changed_by=["shown"]),
        ),
        signals=(
            signal("shown", "View", "A view appeared or was replaced."),
            signal("action", "ViewAction", "The person used a control in a view."),
        ),
        methods=(
            method(
                "dispatch",
                "Act on a view as if the person had.",
                param("view_id", "str", "The view to act on."),
                param("action", "str", "The control's name."),
                param("params", "dict[str, json]", "What the control carried.", optional=True),
                result="json",
            ),
        ),
    ),
    ObjectSpec(
        path="plan",
        doc="Plan mode: the plan the agent proposed.",
        permission="chat.control",
        properties=(prop("latest", "Plan", "The latest plan.", changed_by=["changed"]),),
        signals=(signal("changed", "PlanChange", "A plan was submitted or decided."),),
        methods=(
            method(
                "approve",
                "Approve the plan.",
                param("run_id", "str", "The run whose plan it is.", optional=True),
                result="PlanDecision",
            ),
            method(
                "dismiss",
                "Send the plan back.",
                param("run_id", "str", "The run whose plan it is.", optional=True),
                result="PlanDecision",
            ),
        ),
    ),
    ObjectSpec(
        path="tasks",
        doc="The agent's todo list and its sub-agent tasks.",
        permission="chat.read",
        properties=(
            prop("todos", "list[TodoItem]", "The todo list.", changed_by=["todos_changed"]),
        ),
        signals=(
            signal("created", "TaskEvent", "A task was created."),
            signal("updated", "TaskEvent", "A task changed."),
            signal("iteration", "TaskIteration", "A task loop moved on."),
            signal("snapshot", "TaskSnapshot", "Every task, as it now stands."),
            signal("todos_changed", "Todos", "The todo list changed."),
        ),
    ),
    ObjectSpec(
        path="loop",
        doc="`/loop`: a prompt repeated until done.",
        permission="chat.control",
        properties=(prop("status", "LoopStatus", "Where it is.", changed_by=["changed"]),),
        signals=(signal("changed", "LoopStatus", "It paused, resumed, advanced or stopped."),),
        methods=(
            method("pause", "Pause after this iteration.", result="bool"),
            method("resume", "Carry on.", result="str"),
            method("cancel_pending", "Stop the loop.", result="bool"),
            method("pop_pending", "Take the next iteration.", result="LoopAdvance | None"),
        ),
    ),
    ObjectSpec(
        path="commands",
        doc="Slash commands and skills.",
        permission="commands",
        properties=(
            prop(
                "list", "list[SlashCommand]", "Every slash command.", changed_by=["plugins.changed"]
            ),
            prop("skills", "list[str]", "Skill names.", changed_by=["plugins.changed"]),
            prop(
                "skill_definitions",
                "list[SkillDefinition]",
                "Each skill's description and prompt.",
                changed_by=["plugins.changed"],
            ),
            prop(
                "skill_details",
                "list[SkillDetails]",
                "Each skill's details.",
                changed_by=["plugins.changed"],
            ),
        ),
        methods=(
            method(
                "run",
                "Run a slash command, as the extension. The answer comes back here.",
                param("command", "str", "With its slash: `/ctx`."),
                result="CommandOutcome",
            ),
        ),
    ),
    ObjectSpec(
        path="agents",
        doc="Agent definitions.",
        permission="agents",
        properties=(prop("details", "list[AgentInfo]", "Every agent.", changed_by=["changed"]),),
        signals=(signal("changed", "CollectionChange", "An agent was promoted or discarded."),),
        methods=(
            method(
                "promote_ephemeral",
                "Keep an agent made for one task, as `/agents promote` does.",
                param("name", "str", "The agent to keep."),
                param(
                    "target",
                    "str",
                    "`project` (the default): `.igni/agents/`, committed and the team's, "
                    "as `--project`; or `personal`: `.igni/agents.local/`, kept out of git "
                    "and yours only, as `--personal`.",
                    optional=True,
                ),
                result="PromoteResult",
            ),
            method(
                "discard_ephemeral",
                "Drop an agent made for one task.",
                param("name", "str", "The agent to drop."),
                result="DiscardResult",
            ),
        ),
    ),
    ObjectSpec(
        path="workflows",
        doc="Workflows: scripted runs.",
        permission="workflows",
        properties=(prop("list", "list[Workflow]", "Every workflow.", changed_by=["changed"]),),
        signals=(signal("changed", "CollectionChange", "A workflow run moved on."),),
        methods=(
            method(
                "run",
                "Start a workflow.",
                param("name", "str", "The workflow's name."),
                param(
                    "input",
                    "dict[str, json]",
                    "What the workflow works on, as its own words.",
                    optional=True,
                ),
                param(
                    "secrets",
                    "list[str]",
                    "The only named secrets the run gets; the workflow's own when left out.",
                    optional=True,
                ),
                result="WorkflowRun",
            ),
            method(
                "cancel",
                "Stop a workflow run.",
                param("workflow_run_id", "str", "The run to stop."),
                result="bool",
            ),
            method(
                "retry",
                "Run a failed, cancelled or interrupted run again, from the top.",
                param("workflow_run_id", "str", "The run to try again."),
                result="WorkflowRun",
            ),
        ),
    ),
    ObjectSpec(
        path="scheduler",
        doc="Scheduled tasks.",
        permission="scheduler",
        properties=(
            prop("tasks", "list[ScheduledTask]", "Every scheduled task.", changed_by=["event"]),
        ),
        signals=(signal("event", "SchedulerEvent", "A task started, finished or changed."),),
        methods=(
            method("start", "Start the scheduler."),
            method(
                "run_now",
                "Run a scheduled task's prompt in this session and wait for the answer; refused "
                "for a task with a workflow or named secrets, which `run` starts.",
                param("task_id", "str", "The scheduled task to run."),
                result="str",
            ),
            method(
                "run",
                "Run a scheduled task now, once, in a session of its own with its workflow, "
                "secrets and mode; the occurrence added for it.",
                param("task_id", "str", "The scheduled task to run."),
                result="ScheduledTask",
            ),
            method(
                "cancel",
                "Cancel a scheduled task.",
                param("task_id", "str", "The scheduled task to cancel."),
            ),
            method(
                "create",
                "Schedule a prompt or a workflow, once or repeatedly.",
                param("description", "str", "The prompt it runs; for a workflow, its listed name."),
                param(
                    "when",
                    "str",
                    "When it runs, as `/schedule` reads it: `in 30 minutes`, `daily at 9am`, "
                    "`every 2 hours`.",
                    optional=True,
                ),
                param(
                    "cron",
                    "str",
                    "A five-field cron expression, in place of `when`.",
                    optional=True,
                ),
                param(
                    "time_zone", "str", "The IANA zone; the person's when left out.", optional=True
                ),
                param("workflow", "str", "A workflow to start instead of a prompt.", optional=True),
                param("input", "dict[str, json]", "The workflow's input.", optional=True),
                param("retries", "int", "Tries again a failed run, up to 5 times.", optional=True),
                param(
                    "secrets",
                    "list[str]",
                    "The only named secrets its runs get; all the VM holds when left out.",
                    optional=True,
                ),
                param(
                    "permission_mode",
                    "str",
                    "`default` (Ask) or `dontAsk` (Strict); Auto is the person's.",
                    optional=True,
                ),
                result="ScheduledTask",
            ),
            method(
                "update",
                "Change a pending scheduled task, given in full.",
                param("task_id", "str", "The scheduled task to change."),
                param("description", "str", "The prompt it runs; for a workflow, its listed name."),
                param(
                    "when",
                    "str",
                    "When it runs, as `/schedule` reads it: `in 30 minutes`, `daily at 9am`, "
                    "`every 2 hours`.",
                    optional=True,
                ),
                param(
                    "cron",
                    "str",
                    "A five-field cron expression, in place of `when`.",
                    optional=True,
                ),
                param(
                    "time_zone", "str", "The IANA zone; the person's when left out.", optional=True
                ),
                param("workflow", "str", "A workflow to start instead of a prompt.", optional=True),
                param("input", "dict[str, json]", "The workflow's input.", optional=True),
                param("retries", "int", "Tries again a failed run, up to 5 times.", optional=True),
                param(
                    "secrets",
                    "list[str]",
                    "The only named secrets its runs get; all the VM holds when left out.",
                    optional=True,
                ),
                param(
                    "permission_mode",
                    "str",
                    "`default` or `dontAsk`; left out, the task keeps its mode.",
                    optional=True,
                ),
                result="ScheduledTask",
            ),
            method(
                "delete",
                "Delete a scheduled task and every occurrence of it.",
                param("task_id", "str", "The scheduled task to delete."),
                result="int",
            ),
            method(
                "secret_names",
                "The names of the secrets this VM holds, for a task's `secrets`; never a value.",
                result="list[str]",
            ),
        ),
    ),
    ObjectSpec(
        path="processes",
        doc="Background shells.",
        permission="processes",
        properties=(
            prop("list", "list[ProcessRow]", "Every background shell.", changed_by=["changed"]),
        ),
        signals=(signal("changed", "ProcessEvent", "A shell started, printed or exited."),),
        methods=(
            method(
                "tail",
                "A shell's last lines.",
                param("pid", "int", "The shell to read."),
                param("lines", "int", "200 by default.", optional=True),
                result="ProcessTail",
            ),
            method(
                "stop",
                "Stop a shell.",
                param("pid", "int", "The shell to stop."),
                result="ProcessStop",
            ),
            method(
                "run",
                "Run a command in the project and wait for it.",
                param("command", "str", "The command line to run, in the project."),
                result="ShellResult",
            ),
        ),
    ),
    ObjectSpec(
        path="workspace",
        doc="The project, as far as the extension's workspace grant reaches.",
        permission="workspace",
        properties=(
            prop("root", "str", "The project directory.", changed_by=[_SESSION_MOVED]),
            prop(
                "head",
                "Head | None",
                "Git HEAD; `None` outside a repository.",
                changed_by=["head_changed"],
            ),
        ),
        signals=(
            signal("head_changed", "Head", "HEAD moved.", wire=HostTopic.WORKSPACE_HEAD_CHANGED),
            signal(
                "files_changed",
                "FilesChanged",
                "Files changed, as git sees them, within the grant.",
                wire=HostTopic.WORKSPACE_FILES_CHANGED,
            ),
        ),
        methods=(
            method(
                "read",
                "Read a file in the project.",
                param("path", "str", "The file to read, relative to the project."),
                result="json",
            ),
            method(
                "read_bytes",
                "Read a file in the project as bytes: base64-encoded, with its media type.",
                param("path", "str", "The file to read, relative to the project."),
                result="FileBytes",
            ),
            method(
                "list",
                "List a directory in the project.",
                param(
                    "dir", "str", "The directory to list, relative to the project.", optional=True
                ),
                result="json",
            ),
            method(
                "complete",
                "Complete a path, as `@` does.",
                param("prefix", "str", "What the person has typed so far, as `@` sees it."),
                result="json",
            ),
            method(
                "search",
                "Search the code.",
                param("query", "str", "The text to look for."),
                result="json",
            ),
            method("pick_dir", "Ask the person to pick a folder.", result="json"),
            method(
                "open",
                "Open a file in the project with the application this machine opens it "
                "with — what an extension whose process is sandboxed cannot do itself. "
                "Only a file the workspace grant reaches (`refused` outside the project, "
                "`not_granted` outside `workspacePaths`), and only a document: "
                f"{', '.join(f'`.{s}`' for s in sorted(OPENABLE_SUFFIXES))} "
                "(`invalid` otherwise, and for an executable file). `failed` when nothing "
                "here opened it.",
                param("path", "str", "Relative to the project, or absolute inside it."),
                permission="files.open",
            ),
        ),
    ),
    ObjectSpec(
        path="models",
        doc="Models.",
        permission="models",
        properties=(
            prop("registry", "ModelRegistry", "Every model igni knows.", changed_by=["changed"]),
            prop(
                "current",
                "str",
                "The model in use. Writable: setting it switches.",
                changed_by=["changed"],
                writable=True,
            ),
        ),
        signals=(
            signal("changed", "ModelChange", "The model in use changed."),
            signal(
                "completion_delta",
                "CompletionDelta",
                "The next piece of a `complete` answer. Sent only to the extension that asked.",
                permission="models.complete",
            ),
        ),
        methods=(
            method(
                "complete",
                "Ask the model in use to answer `prompt`, once: no tools, no session, no history "
                "and no instructions of igni's own, so the model can only write the answer. "
                "Returns the whole answer; each piece is also sent as `completion_delta` while "
                "it is written. `failed` with the model's reason when it answers with an error; "
                "`refused` in a headless run.",
                param("prompt", "str", "Everything the model is to read."),
                param(
                    "request_id",
                    "str",
                    "Names this call in its `completion_delta` signals, so several calls at once "
                    "are told apart. Empty when not given.",
                    optional=True,
                ),
                result="str",
                permission="models.complete",
            ),
        ),
    ),
    ObjectSpec(
        path="mcp",
        doc="MCP servers.",
        permission="mcp",
        properties=(
            prop("servers", "list[McpServer]", "Every server.", changed_by=["changed"]),
            prop("status", "list[McpServer]", "Each server's status.", changed_by=["changed"]),
            prop(
                "details",
                "list[McpServerDetails]",
                "Each server's tools and details.",
                changed_by=["changed"],
            ),
        ),
        signals=(
            signal(
                "changed", "CollectionChange", "A server connected, disconnected or changed tools."
            ),
        ),
        methods=(
            method("connect", "Connect a server.", param("name", "str", "The server to connect.")),
            method(
                "disconnect",
                "Disconnect a server.",
                param("name", "str", "The server to disconnect."),
            ),
            method("ensure", "Start the servers that should be running.", result="McpInit"),
            method(
                "set_tool_enabled",
                "Offer or withhold one tool.",
                param("server", "str", "The server the tool belongs to."),
                param("tool", "str", "The tool's name."),
                param("on", "bool", "True to offer the tool, false to withhold it."),
                result="McpToolToggle",
            ),
            method(
                "set_session_headers",
                "Send headers to an HTTP or SSE server in this session only: the person's token.",
                param("name", "str", "The server to send them to."),
                param(
                    "headers",
                    "dict[str, str]",
                    "Header names and values, over the server's own; `{}` drops them.",
                ),
                result="McpSessionHeaders",
            ),
        ),
    ),
    ObjectSpec(
        path="plugins",
        doc="Plugins and marketplaces.",
        permission="plugins",
        properties=(
            prop(
                "installed", "list[PluginInfo]", "Every installed plugin.", changed_by=["changed"]
            ),
            prop("marketplaces", "list[Marketplace]", "Every marketplace.", changed_by=["changed"]),
        ),
        signals=(signal("changed", "CollectionChange", "A plugin or marketplace changed."),),
        methods=(
            method(
                "contents",
                "What a plugin carries.",
                param("name", "str", "The plugin to read."),
                result="PluginContents",
            ),
            method(
                "preview",
                "What a plugin would install.",
                param(
                    "source",
                    "str",
                    "Where the plugin is fetched from: a git URL, followed by `[<subdirectory>]` when the plugin lives in a subdirectory of that repository.",
                ),
                param(
                    "branch",
                    "str",
                    "The branch to read; empty for the repository's default branch.",
                    optional=True,
                ),
                param(
                    "subdir",
                    "str",
                    "The folder inside the repository that holds the plugin; empty for its root.",
                    optional=True,
                ),
                result="PluginContents",
            ),
            method(
                "install",
                "Install a plugin.",
                param("ref", "str", "A git URL, or `@<marketplace>/<plugin>`."),
                param(
                    "install_ref",
                    "str",
                    "The branch, tag or commit to check out; when absent, the marketplace's choice or the default branch.",
                    optional=True,
                ),
            ),
            method(
                "update",
                "Update a plugin.",
                param("name", "str", "The plugin to update."),
                param(
                    "install_ref",
                    "str",
                    "The branch, tag or commit to move to; when absent, the plugin's own branch.",
                    optional=True,
                ),
            ),
            method("remove", "Remove a plugin.", param("name", "str", "The plugin to remove.")),
            method(
                "set_enabled",
                "Enable or disable a plugin.",
                param("name", "str", "The plugin to turn on or off."),
                param("on", "bool", "True to enable the plugin, false to disable it."),
            ),
            method(
                "add_marketplace",
                "Add a marketplace.",
                param("url", "str", "The marketplace's git URL."),
            ),
            method(
                "remove_marketplace",
                "Remove a marketplace.",
                param("name", "str", "The marketplace to remove."),
            ),
            method(
                "refresh_marketplaces",
                "Refresh marketplaces.",
                param(
                    "name",
                    "str",
                    "The marketplace to refresh; empty for all of them.",
                    optional=True,
                ),
            ),
        ),
    ),
    ObjectSpec(
        path="extensions",
        doc="Installed extensions. Read-only, apart from this extension's own settings.",
        permission="extensions",
        properties=(
            prop(
                "installed",
                "list[ExtensionInfo]",
                "Every installed extension.",
                changed_by=["state_changed"],
            ),
        ),
        signals=(
            signal(
                "state_changed",
                "ExtensionStateChange",
                "An extension's health moved.",
                wire=HostTopic.EXTENSION_STATE_CHANGED,
            ),
        ),
        methods=(
            method(
                "set_settings",
                "Change this extension's own settings.",
                param(
                    "values",
                    "dict[str, json]",
                    "The settings to change, by name; a setting left out keeps its value.",
                ),
                result="SettingsChange",
                always=True,
            ),
        ),
    ),
    ObjectSpec(
        path="hooks",
        doc="Hooks.",
        permission="hooks",
        properties=(prop("details", "list[HookEntry]", "Every hook.", changed_by=["changed"]),),
        signals=(signal("changed", "CollectionChange", "Hooks were reloaded."),),
        methods=(
            method("reload", "Reload hooks."),
            method("fire_session_start", "Run the session-start hooks."),
        ),
    ),
    ObjectSpec(
        path="permissions",
        doc="What the agent may do without asking.",
        permission="permissions",
        properties=(
            prop(
                "mode",
                "str",
                "`default`, `plan`, `acceptEdits`, `bypassPermissions` or `unchecked`.",
                changed_by=["mode_changed"],
            ),
        ),
        signals=(signal("mode_changed", "PermissionModeChange", "The mode changed."),),
        methods=(
            method(
                "check",
                "Would this tool call be allowed, asked or denied? One of `allow`, `ask` "
                "or `deny`.",
                param("tool_name", "str", "The tool the call would make."),
                param(
                    "func_name", "str", "The function the call would make, when it is not a tool."
                ),
                param(
                    "tool_args",
                    "dict[str, json]",
                    "The arguments the call would carry.",
                    optional=True,
                ),
                result="str",
            ),
            method(
                "save_rule",
                "Save a permission rule.",
                param("rule", "str", "What the rule matches, as the rules are written."),
                param("level", "str", "`allow`, `ask` or `deny`."),
            ),
            method(
                "mode_state",
                "The mode now, the mode the session started in, and the modes it may take.",
                result="PermissionModeState",
            ),
            method(
                "set_mode",
                "Switch the session's mode, as the mode chip does; never past the policy.",
                param(
                    "mode",
                    "str",
                    "`default`, `plan`, `acceptEdits`, `bypassPermissions`, `dontAsk` or "
                    "`unchecked`.",
                ),
                result="PermissionModeState",
            ),
        ),
    ),
    ObjectSpec(
        path="policy",
        doc="The group policy in force.",
        permission="policy",
        properties=(
            prop("pack", "PolicyPack", "The group's policy pack.", changed_by=["account.changed"]),
        ),
    ),
    ObjectSpec(
        path="account",
        doc="Whether the person is signed in to igni. Never their session or a credential.",
        permission="account",
        properties=(prop("status", "Account", "Who is signed in.", changed_by=["changed"]),),
        signals=(signal("changed", "Account", "Someone signed in or out."),),
        methods=(
            method("sign_in", "Start the person's own sign-in. Its result is theirs."),
            method("sign_out", "Sign the person out.", result="Account"),
        ),
    ),
    ObjectSpec(
        path="notifications",
        doc="The floor's notifications. Its own always; everyone's with `notifications`.",
        permission="notifications",
        properties=(
            prop(
                "list",
                "list[NotificationEntry]",
                "Newest first.",
                changed_by=["changed"],
                always=True,
            ),
            prop(
                "unread",
                "NotificationCounts",
                "Unread counts.",
                changed_by=["changed"],
                always=True,
            ),
        ),
        signals=(signal("changed", "NotificationCounts", "The counts moved.", always=True),),
        methods=(
            method(
                "notify",
                "Tell the person at this machine something. It never leaves the machine.",
                param("notification", "LocalNotification", "The notification to show."),
                always=True,
            ),
            method(
                "mark_read",
                "Mark notifications read: these ids, one source, or all of them.",
                param(
                    "ids",
                    "list[str]",
                    "The notifications to mark read; empty with a source marks that source's, empty with neither marks all of them.",
                    optional=True,
                ),
                param(
                    "source",
                    "str",
                    "The extension whose notifications to mark read.",
                    optional=True,
                ),
                result="NotificationCounts",
                always=True,
            ),
        ),
    ),
    ObjectSpec(
        path="self",
        doc="This extension, as the host sees it.",
        permission=None,
        properties=(
            prop("id", "str", "Its manifest id.", constant=True),
            prop(
                "settings",
                "dict[str, json]",
                "Its settings. Writable.",
                changed_by=["settings_changed"],
                writable=True,
            ),
            prop("state", "ExtensionInfo", "Its own entry.", changed_by=["state_changed"]),
            prop(
                "web_url",
                "str | None",
                "Its home on the web: its service's URL, when it has one.",
                changed_by=["settings_changed"],
            ),
        ),
        signals=(
            signal("settings_changed", "SettingsChange", "Its settings changed."),
            signal("state_changed", "ExtensionStateChange", "Its health moved."),
        ),
        methods=(
            method(
                "busy",
                "Say this extension is working inside igni's process, so the process is not "
                "suspended under it (in the cloud, its VM). A lease for `reason`: it expires "
                "after `ttl_seconds` (default and at most 600) unless renewed by calling "
                "again with the same reason, so an extension that stops answering cannot "
                "keep igni awake. Shown in `app.activity`'s `busy`.",
                param(
                    "reason",
                    "str",
                    "What this extension is busy with, in its own words; a second lease for the same reason renews the first.",
                ),
                param("ttl_seconds", "float", "Default and at most 600.", optional=True),
                result="BusyLease",
            ),
            method(
                "done",
                "Let go of the lease `busy` took for `reason`. Nothing happens if there is none.",
                param("reason", "str", "The lease to let go of."),
            ),
        ),
    ),
)


HOST_SCHEMA = HostSchema(
    version=SCHEMA_VERSION,
    permissions=PERMISSIONS,
    types=TYPES,
    objects=OBJECTS,
)

__all__ = ["HOST_SCHEMA", "SCHEMA_VERSION"]
