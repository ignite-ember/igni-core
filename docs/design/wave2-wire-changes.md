# Wave 2: what changed on the wire and in the host object model

Branch `feat/job-secrets-mcp-oauth-edit-approve`, on top of wave 1
(`feat/mcp-http-schedules-retry-tool`). Host schema **1.18.0** (from 1.16.0; 1.17.0 for items 1–3, 1.18.0 with item 4);
`docs/host-schema.json`, `docs/rpc-contract.json` and `docs/wire-schema.json`
are regenerated. Nothing model-facing changed: no tool name, description,
argument schema or prompt.

## 1. Secrets scoped to a run

A run that names `secrets` gets only those in its shell commands (its agents',
a resumed turn's, its `tool()` calls'). `null` / left out: every secret the VM
holds, as before. `[]`: none. A name the VM does not hold refuses the start.
Names follow `^[A-Za-z_][A-Za-z0-9_]*$`, at most 64.

| Where | Change |
|---|---|
| RPC `run_workflow` (`WorkflowRunRequest`) | new `secrets: list[str] \| null`. Null falls back to the workflow's `meta.secrets`. A missing name fails the call (`ValueError`: `the run names secrets this VM does not hold: X`). |
| RPC `retry_workflow_run` | unchanged; the retry keeps the old run's names. |
| `get_workflow_run` (`WorkflowRunDetail`) | new `secrets: list[str] \| null` — the names the run got. |
| `list_workflows` (`WorkflowListItem`) | new `secrets: list[str] \| null` — the workflow's own default (`meta.secrets`). |
| workflow event `workflow_started` | payload carries `secrets` only when the run declared them. |
| RPC `create_scheduled_task` / `update_scheduled_task` | new `secrets: list[str] \| null` (update replaces it, like every other field). |
| `ScheduledTask` (every scheduler RPC that returns one) | new `secrets: list[str] \| null`. |
| `ScheduledRun` (`get_scheduled_task_runs`) | new `secrets: list[str] \| null` — names the run got. A run naming a missing secret ends `failed` with `The task names secrets this VM does not hold: X.` |
| Host `workflows.run` | new optional param `secrets: list[str]`. |
| Host `scheduler.create` / `scheduler.update` | new optional param `secrets: list[str]`. |
| Host types `Workflow`, `ScheduledTask` | new field `secrets: list[str] \| None`. |

Migration `b7d1f4a9c2e8` adds `scheduler_tasks.secrets` and `scheduler_runs.secrets` (nullable JSON text).

**UI owed (igni-app, and chat-react where it shows runs):** on a scheduled task's
form and on "run workflow", a multi-select of the VM's secret names (the names
come from the new RPC below; igni never sends values), with "all secrets"
(null) as the default and "none" as an explicit choice; show the names on a
run's detail.

New RPC `list_secret_names` (session scope, no arguments) answers
`{"names": ["QA_A", ...]}`: the names of the secrets the VM holds, sorted,
never a value. Host member `scheduler.secret_names()` returns the same list.

**Reported to igni server.** From a cloud VM only, igni sends `PUT
/v1/me/secrets/uses` with `{"uses": [{"kind": "scheduled_task" | "workflow",
"name", "secrets": [NAME]}]}` (names only) whenever the set changes: a
scheduled task made, changed or deleted over RPC, the tasks read when the
scheduler starts, the workflows listed (`meta.secrets`). A pending task is
reported under the first line of its `description`, a workflow under its
`meta.name`; a job that names no secrets is left out. It goes out 2 s after the
last change, once; an unchanged set is not sent again; nothing is sent before
the scheduled tasks were read (an empty report would replace the VM's last
one). A failure is logged and the next change sends again; a 404 (a server
from before the report) is not an error. Names igni server could not hold (not
`^[A-Z_][A-Z0-9_]{0,127}$`) are left out; at most 1,000 jobs and 100 names
each.

## 2. OAuth for MCP (client credentials)

`.mcp.json` / `MCPServerConfig` gain `oauth`:

```json
"oauth": {
  "token_url": "https://login.example.com/oauth/token",
  "client_id": "igni-app",
  "client_secret": "${secret:ISORA_CLIENT_SECRET}",
  "scopes": ["mcp.read"],
  "audience": "https://mcp.example.com"
}
```

No RPC change: the per-person token is still `set_mcp_session_headers`
(`host.mcp.set_session_headers`) with `Authorization`, which wins over the
grant (no token is fetched then). Connect failures say `no OAuth token: the
token endpoint <url> answered <status>`.

## 3. Editing a tool call before approving it

| Message / member | Change |
|---|---|
| `hitl_request` (in `run_paused.requirements`, and `waiting_approvals`) | new `editable: bool`. True for an agent's own paused call (main team or a sub-agent's Agno pause) whose tool is not `exit_plan_mode` / `ask_user` / `get_user_input`. A tool hook's single-call question (the Bypass guard's, a skipped pause) is never editable. |
| `hitl_response` | new `edited_args: object \| null`. |
| `hitl_decision` (in `hitl_response_batch`) | new `edited_args: object \| null`. |
| `requirement_resolved` | new `edited: bool`, `original_args: object \| null`, `edited_args: object \| null` (set only for an edited call). |
| `error` | new code `edit_refused`. |
| Host `chat.approvals.answer` | new optional param `edited_args`. |
| Host type `ApprovalAnswer` (for `answer_all`) | new optional field `edited_args`. |
| Host type `Approval` | new field `editable`. |
| Host signal `chat.approvals.resolved` (`ApprovalResolved`) | new field `edited`. |

Rules: `edited_args` goes with `action: "confirm"` and `choice: "once"` (or
empty) only. igni checks it against the tool's argument JSON Schema and asks
the permission rules about the edited call; a `deny` refuses it. A refused edit
answers nothing in the whole message: the client gets `error` with code
`edit_refused` (text names the request and why) and every request keeps
waiting — no `requirement_resolved` is sent, so the dialog must stay open and
let the person answer again. An accepted edit runs the tool with the person's
arguments; protected paths, blocked commands and the Bypass guard check them
as the call runs. The model reads the tool's result as for any call. The audit
entry of the call gains `edited_arg_names` (names only, never values).

**SDK owed (igni-sdk):** the wire models in `igni-client` (Python and TS) for
the four messages above and the `edit_refused` code; `contracts/` regenerated
from these docs; host-object typings for the new params/fields; an
`approve(..., edited_args=...)` on the client and a `relay` pass-through.
igni-core's `test_igni_client_matches_the_protocol` fails until the SDK models
carry `editable`, `edited`, `original_args` and `edited_args`.

**chat-react owed:** on an approval card whose request is `editable`, an
"Edit" affordance that opens the arguments (JSON, or per-field for simple
types), sends `confirm` + `once` + `edited_args`, keeps the card open on an
`edit_refused` error (showing its text), and shows "edited" on the resolved
card (with before/after on expand).


## 4. A session's permission mode, without slash commands

| Where | Change |
|---|---|
| RPC `get_permission_mode` (session, no args) | → `PermissionModeState` |
| RPC `set_permission_mode {mode}` (session) | → `PermissionModeState`; goes through the same coordinator as the slash commands and the mode chip, so managed settings, group policy, `allow_bypass` and the VM's approvals policy are never loosened. A refused or unknown mode fails with the new RPC error code **`mode_refused`** and the reason (no `Error:` prefix); nothing moves and no push is sent. A change sends `permission_mode_changed` as today. |
| `PermissionModeState` | `mode` (wire value), `label` (the composer chip's name: `default` Execute, `plan` Plan, `acceptEdits` Accept edits, `bypassPermissions` Auto, `dontAsk` Don't ask, `unchecked` Unchecked), `started_in`, `allowed` (wire values the policy permits now), `locked_by` (`"organisation"` for managed settings, `"group"` for group policy or the VM's approvals policy, or null). |
| `RpcErrorCode` | new `mode_refused`. |
| Host `permissions.mode_state()` / `permissions.set_mode(mode)` | the two RPCs; host type `PermissionModeState`. |

Labels are the composer chip's (`igni-app/clients/web/src/components/composer/permissionModes.ts`).
The scheduled-task run view uses Ask/Auto/Strict for `default`/`bypassPermissions`/`dontAsk`,
which differs from the chip for `default` (Execute) and `dontAsk` (Don't ask); a host showing
both should pick one vocabulary.
