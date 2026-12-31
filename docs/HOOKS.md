# Hooks

Hooks are shell commands or HTTP calls that execute in response to agent lifecycle events. They let you automate workflows around tool execution — auto-format after every file write, run linters before commits, enforce security policies, log tool usage, or inject context at session start.

igni's hook system is **compatible with Claude Code's** hook format. If you already have Claude Code hooks, they work in igni out of the box.

## Overview

```
Agent calls edit_file
    │
    ▼
┌──────────────────────┐
│  PreToolUse hooks    │ ← can block, allow, or add context
│  (run in parallel)   │
└──────────┬───────────┘
           │ approved
           ▼
┌──────────────────────┐
│  Tool executes       │
└──────────┬───────────┘
           │
           ▼
┌──────────────────────┐
│  PostToolUse hooks   │ ← can log, format, validate output
│  (run in parallel)   │
└──────────────────────┘
```

---

## Hook Events

| Event | When It Fires | Can Block? | Use Case |
|---|---|---|---|
| `PreToolUse` | Before any tool call | Yes | Security validation, permission overrides (see [Output](#output-json-on-stdout) for what a hook may answer) |
| `PostToolUse` | After tool succeeds | No | Auto-formatting, logging, validation |
| `PostToolUseFailure` | After tool fails | No | Error logging, retry context |
| `UserPromptSubmit` | When user sends a message | Yes | Prompt validation, context injection |
| `SessionStart` | When session begins or resumes | No | Environment setup, context loading |
| `SessionEnd` | When session terminates | No | Cleanup, reporting |
| `Stop` | When agent wants to finish | Yes | Completion validation (did tests run?) |
| `SubagentStart` | When a sub-team spawns | No | Logging, resource tracking |
| `SubagentStop` | When a sub-team finishes | No | Result validation |
| `PlanSubmit` | When the agent submits a plan (`exit_plan_mode`), before the person sees it | Yes | Plan quality gates (does it name the files?) |
| `Notification` | *(reserved for future use — nothing fires it)* | No | Custom notification handlers |

### Permission events

Fired around a permission decision, wherever it is made — in the tool
pipeline, or at the approval pause before it (the dialog in the app, the
policy that settles a pause in `igni -m`). Both carry
`{session_id, tool_name, tool_args}`; `PermissionDenied` adds a
`reason` naming who blocked the call — `pre_tool_use_hook`,
`permission_evaluator` (a deny rule, a mode, `--read-only`) or `person`
(declined in the approval dialog). There is no `rule` field on either.

| Event | When It Fires | Can Block? | Use Case |
|---|---|---|---|
| `PermissionRequest` | The evaluator returned `ASK` and the request is about to be put to the user | No | Audit who was asked for what; route approvals to Slack |
| `PermissionDenied` | `DENY` won — a deny rule, a plan-mode block, `--read-only`, headless mode with no matching allow, or the person declined | No | Alerting on blocked tools; explaining refusals in your own words |

`PreToolUse` is the one that can *change* the answer; these two
observe the decision after it is made.

### Compaction events

Fired around `/compact` and around the automatic trigger when input
tokens approach the model's context window.

| Event | When It Fires | Can Block? | Payload |
|---|---|---|---|
| `PreCompact` | Before context is compacted | Yes — exit 2 or `continue: false` cancels the compaction, manual or automatic, and `/compact` shows the hook's message | `{session_id, scope: "manual"\|"auto", tokens_before}` |
| `PostCompact` | After it completes | No | `{session_id, scope, tokens_before, summary_chars}` |

`tokens_before` is the input-token count that set off an automatic
compaction; a manual `/compact` has no such count and sends `0`.
`summary_chars` is the length of the summary that replaced the history.

Use these for export-before-compact, or to drive your own
context-budget strategy from a plugin.

### Scheduler events

Fired by `core/tools/schedule.py` around the tasks behind
`/schedule` — cron and one-shot. Distinct from
`SubagentStart`/`SubagentStop`, which cover within-turn dispatch;
these cover the longer-lived scheduled-execution layer.

| Event | When It Fires | Can Block? | Payload |
|---|---|---|---|
| `TaskCreated` | The scheduler picks a due task up and starts running it — not when it is scheduled | No | `{session_id, task_id, description, run_session_id}` |
| `TaskCompleted` | The run ends, in success, an error or a timeout | No | `{session_id, task_id, description, status: "completed"\|"error", run_session_id}` |

`session_id` is the scheduler's own session that runs the task, not the
session that scheduled it.

### Other

| Event | When It Fires | Can Block? | Payload |
|---|---|---|---|
| `StopFailure` | A run ends in an unhandled exception rather than normal completion. Paired with `Stop` | No | `{session_id, error, error_type}` |
| `InstructionsLoaded` | Subdirectory or path-scoped rules surface lazily (`RulesIndex.consume_path`) after a file tool with a path argument (`edit_file`, `save_file`, …) touched their folder. It does not fire at session start, and a file read through the shell (`cat sub/x.py`) surfaces nothing | No | `{session_id, source: "rules_index", files: [str], bytes}` |

Every event in `HookEvent` is on this page, and
`tests/test_every_hook_event_is_documented.py` fails if one is added
without a row. Eight of them were missing when that rule was written
— `PermissionRequest`, `PermissionDenied`, `PreCompact`,
`PostCompact`, `TaskCreated`, `TaskCompleted`, `StopFailure` and
`InstructionsLoaded` — all of them firing in the product and none of
them findable by anyone reading this page.

---

## Configuration

Hooks are defined in settings files, with the same format as Claude Code:

### File Locations

| Location | Scope | Shared? |
|---|---|---|
| `~/.igni/settings.json` | All projects | No (personal) |
| `.igni/settings.json` | This project | Yes (commit to repo) |
| `.igni/settings.local.json` | This project | No (gitignored) |

A project's hooks — in `.igni/settings*.json` and, with cross-tool support, `.claude/settings*.json` — load only once the folder is trusted. In an untrusted folder only your own (`~/.igni`, `~/.claude`) and your organisation's hooks run. See [Workspace trust](CONFIGURATION.md#workspace-trust).

### Your organisation's hooks (`hooks.group`)

Hooks your organisation's group policy ships — its hooks file under `group-policy/hooks/` and the hooks of any plugin the policy installs — run on your machine, as you, outside the agent's permissions. The agent's `--strict` / `--read-only` denies do not reach them. Whether they run is your call, set in your own `~/.igni/config.yaml`:

```yaml
hooks:
  group: run      # run | ask | refuse
```

| Value | What happens |
|---|---|
| `run` (default) | The group's hooks run. |
| `ask` | Before a group hook first runs you see its command (or URL, MCP tool, prompt) and the file it came from, and it runs only if you say yes. The answer is kept in `~/.igni/group-hook-decisions.json` per version of the hook: if the group changes the hook, you are asked again. With nobody to answer — a headless run (`-m`, `-p`), or an event that fires outside a run — an unanswered hook does not run. |
| `refuse` | No group hook runs. |

`--strict` means at least `ask`. Only your own `~/.igni/config.yaml` and the command line set this: a value in a project's `.igni/config*.yaml`, the group policy or the managed-settings file is ignored with a warning. A group hook that is not run is skipped the way a failing hook is: it neither runs nor blocks the tool call. Your own hooks and your project's are not affected. Delete `~/.igni/group-hook-decisions.json` to be asked again about every hook.

### Format

Each entry carries its own `matcher`. Claude Code's nested form — `{"matcher": "Bash", "hooks": [{"type": "command", "command": ...}]}` — is read too, each inner hook taking the group's matcher, and so is a Claude Code plugin's `hooks/hooks.json` wrapped in `{"hooks": {...}}`. A command hook with no `command` is skipped with a warning.

```json
{
  "hooks": {
    "PreToolUse": [
      {
        "type": "command",
        "command": ".igni/hooks/validate.sh",
        "matcher": "run_shell_command|save_file|edit_file",
        "timeout": 10000
      }
    ],
    "PostToolUse": [
      {
        "type": "command",
        "command": ".igni/hooks/format.sh",
        "matcher": "save_file|edit_file|edit_file_replace_all|create_file"
      }
    ],
    "SessionStart": [
      {
        "type": "command",
        "command": ".igni/hooks/setup-env.sh"
      }
    ],
    "Stop": [
      {
        "type": "command",
        "command": ".igni/hooks/check-tests.sh"
      }
    ]
  }
}
```

### Hook Types

**Command hooks** — run a shell script:
```json
{
  "type": "command",
  "command": ".igni/hooks/format.sh",
  "matcher": "save_file|edit_file|edit_file_replace_all|create_file",
  "timeout": 10000
}
```

**HTTP hooks** — POST to a URL:
```json
{
  "type": "http",
  "url": "https://hooks.internal.corp.com/validate",
  "headers": {
    "Authorization": "Bearer ${HOOK_API_KEY}"
  },
  "matcher": "run_shell_command",
  "timeout": 10000
}
```

**Fields:**

| Field | Required | Description |
|---|---|---|
| `type` | Yes | `"command"` or `"http"` |
| `command` / `url` | Yes | Shell command or HTTP endpoint |
| `matcher` | No | Which tools/agents trigger the hook — see [Matchers](#matchers) |
| `timeout` | No | Milliseconds before the hook is killed (default: 10 000) |
| `background` | No | `true` for fire-and-forget hooks that don't block the agent |
| `asyncRewake` | No | Command hooks: runs in the background like `background`, and if it exits 2 its note reaches the agent as a system reminder on the next turn. The note is the `systemMessage` of the JSON it prints on stdout; when stdout is not JSON (plain text or nothing), its stderr; and `Blocked by hook` when neither gives one. Plain text on stdout is never read. `async_rewake` is accepted too |
| `headers` | No | HTTP headers (supports `${ENV_VAR}` expansion) |

---

## Matchers

Matchers filter when a hook fires. Only hooks whose matcher matches the tool name (or agent name) will execute. As in Claude Code, a matcher has three forms:

- empty or `*` matches everything;
- a plain name or a `|` list of names (`run_shell_command`, `save_file|edit_file`) is an **exact** match — `run_shell` does not match `run_shell_command`;
- anything else is a regular expression, searched anywhere in the name (`run_shell.*`, `mcp__.*`, `^edit`).

| Event | Matcher Field | Examples |
|---|---|---|
| `PreToolUse` / `PostToolUse` / `PostToolUseFailure` | **Internal tool function name** (not the friendly catalog name) | `run_shell_command`, `save_file\|edit_file`, `mcp__.*` |
| `SubagentStart` / `SubagentStop` | Agent name | `coder`, `explorer` |
| `SessionStart` / `SessionEnd` / `Stop` / `UserPromptSubmit` | *(no target — matcher not used)* | Omit matcher |

> ⚠️ **Matcher gotcha**: the matcher is checked against the **internal tool
> function name** (the Agno-registered function), NOT the friendly catalog
> name from [TOOLS.md](TOOLS.md). A matcher of `"Bash"` will never fire —
> the actual function is `run_shell_command`. Use this translation table:
>
> | Friendly catalog name | Use this in `matcher` |
> |---|---|
> | `Bash` | `run_shell_command` — plus `read_process_output`, `await_process`, `watch_process`, `stop_process`, `list_processes` for the background-process verbs |
> | `Write` | `save_file` |
> | `Edit` | `edit_file` / `edit_file_replace_all` / `create_file` |
> | `NotebookEdit` | `notebook_read` / `notebook_read_cell` / `notebook_edit_cell` / `notebook_add_cell` / `notebook_remove_cell` |
> | `WebSearch` | `web_search` / `search_news` |
> | `WebFetch` | `fetch_url` / `fetch_json` |
> | `Schedule` | `schedule_task` / `list_scheduled_tasks` / `cancel_scheduled_task` |
> | `ReadDocument` | `read_document` |
>
> Note `create_file` sits under `Edit`, not `Write` — `Write` is a
> write-only `FileTools` that registers `save_file` and nothing else.
>
> There are no `Read` / `Grep` / `Glob` / `LS` rows because there are no
> such toolkits: reading, searching and listing all go through `Bash`
> (`cat` / `rg` / `find`), so a matcher for those file operations is a
> matcher on `run_shell_command`. See [TOOLS.md](TOOLS.md).

**Examples (corrected):**
```json
"matcher": "run_shell_command"        // only shell tool calls
"matcher": "save_file|edit_file"      // Write or Edit
"matcher": "mcp__.*"                  // any MCP tool
"matcher": ""                         // all (or omit matcher)
```

---

## Input & Output Format

### Input (JSON on stdin)

Every hook receives a JSON object on stdin with common fields plus event-specific data:

**Common fields (all events):**
```json
{
  "session_id": "abc-123"
}
```

**PreToolUse / PostToolUse:**
```json
{
  "session_id": "abc-123",
  "tool_name": "edit_file",
  "tool_args": {
    "file_path": "/path/to/file.py",
    "old_string": "def foo():",
    "new_string": "def bar():"
  },
  "result_preview": "..."    // PostToolUse only
  // "error": "..."          // PostToolUseFailure only
}
```

`tool_name` carries the **internal tool function name** — the same value
a `matcher` is tested against, never the friendly catalog name. A payload
can contain `edit_file` or `run_shell_command`; it can never contain
`Edit` or `Bash`. An extension's tool is matched by its registered name,
`mcp_ext:<extension id>_<tool>` (`mcp_ext:acme.tickets_lookup_ticket`).
That is not the name the model is sent: providers accept only
`[a-zA-Z0-9_-]`, so igni renames it at the provider boundary
(`mcp_ext_acme_tickets_lookup_ticket`) and maps the call back before
anything here sees it. An *extension's* hook (EXTENSIBILITY.md) is also
given `tool_manifest_name`, the `<id>.<tool>` form its manifest uses.

A tool that fails reaches the model as its error, marked failed, and is
reported as `PostToolUseFailure`, not `PostToolUse`.

Two more things the wire shape guarantees:

- **Every `tool_args` value is a string.** Args are stringified before
  they are sent, so an `int` argument such as `stop_process`'s `pid`
  arrives as `"4242"`, not `4242`. Each value is also truncated to 500
  characters, so a large `new_string` or file body reaches the hook
  clipped — never assume you received the whole argument.
- **`session_id` is on every payload**, including this one. It is
  injected at the wire boundary rather than by each event, so the key is
  always present even when the session id is the empty string.

**UserPromptSubmit:**
```json
{
  "message": "Add tests for the auth module",
  "session_id": "abc-123"
}
```

**Stop:**
```json
{
  "session_id": "abc-123",
  "response": "I've completed the changes..."
}
```

**SubagentStart:**
```json
{
  "session_id": "abc-123",
  "agent_name": "coder",
  "task": "Write the auth module"
}
```

**PlanSubmit:**
```json
{
  "session_id": "abc-123",
  "plan": "## Plan\n1. Change `app/auth.py` …",
  "attempt": 0
}
```

`attempt` counts the plans rejected since the agent entered plan mode.
A block (exit 2, or `"continue": false`) sends the plan back to the agent
with the hook's `systemMessage`; it may do more work and submit again.

**SubagentStop:**
```json
{
  "session_id": "abc-123",
  "agent_name": "coder",
  "result_preview": "Done. Created auth.py with..."
}
```

### Output (JSON on stdout)

```json
{
  "continue": true,
  "systemMessage": "Optional message shown to the agent"
}
```

A `PreToolUse` hook may also answer
`{"hookSpecificOutput": {"permissionDecision": "allow" | "deny" | "ask"}}`
(or a bare `permissionDecision`). What it does, and what it cannot:

- `deny` blocks the call, with the hook's `systemMessage` (or a default
  reason) as what the agent reads; `ask` is refused too, since a hook has
  no way to put a question to the person.
- `allow` skips the permission rules and the bypass guard for the call;
  protected paths and blocked commands are still checked. It cannot
  answer an approval
  the call has already stopped for: a tool that needs the person's
  approval pauses *before* `PreToolUse` runs, so a run with no allow rule
  for it still asks (or, headless, pauses and exits 1). Use an allow rule
  for that.
- `hookSpecificOutput.updatedInput` is **not supported**: igni ignores it
  and the tool runs with the model's arguments. Only an extension's
  `PreToolUse` hook can change a call's input (EXTENSIBILITY.md).

### Exit Codes

| Code | Meaning |
|---|---|
| `0` | Success — continue execution, parse stdout for JSON |
| `2` | Block — prevent the tool call (PreToolUse) or reject stop (Stop) |
| Other | Non-blocking error — log and continue |

---

## Examples

### 1. Auto-Format After File Writes

Run Prettier/Black/Ruff after every file write:

```bash
#!/bin/bash
# .igni/hooks/format.sh
# Hook: PostToolUse, matcher: save_file|edit_file

input=$(cat)
file_path=$(echo "$input" | jq -r '.tool_args.file_path // empty')

if [[ -z "$file_path" ]]; then
  exit 0
fi

case "$file_path" in
  *.py)
    ruff format "$file_path" 2>/dev/null
    ;;
  *.js|*.ts|*.jsx|*.tsx)
    npx prettier --write "$file_path" 2>/dev/null
    ;;
  *.go)
    gofmt -w "$file_path" 2>/dev/null
    ;;
esac

echo '{"continue": true}'
```

```json
{
  "hooks": {
    "PostToolUse": [
      {
        "type": "command",
        "command": ".igni/hooks/format.sh",
        "matcher": "save_file|edit_file"
      }
    ]
  }
}
```

### 2. Block Dangerous Shell Commands

Prevent destructive operations:

```bash
#!/bin/bash
# .igni/hooks/validate-bash.sh
# Hook: PreToolUse, matcher: run_shell_command

input=$(cat)
command=$(echo "$input" | jq -r '.tool_args.command // empty')

# Block dangerous patterns
if echo "$command" | grep -qE '(rm -rf /|:()\{|DROP TABLE|TRUNCATE|--force)'; then
  echo '{"continue": false, "systemMessage": "Blocked: destructive command detected"}'
  exit 2
fi

echo '{"continue": true}'
```

### 3. Ensure Tests Run Before Completion

Don't let the agent stop without running tests:

```bash
#!/bin/bash
# .igni/hooks/check-tests.sh
# Hook: Stop

input=$(cat)
response=$(echo "$input" | jq -r '.response // empty')

# Check if the agent's response mentions running tests
if ! echo "$response" | grep -qiE '(pytest|npm test|cargo test|test.*pass)'; then
  cat << 'EOF'
{"continue": false, "systemMessage": "Please run the test suite before finishing. Use pytest, npm test, or the project's test command."}
EOF
  exit 2
fi

echo '{"continue": true}'
```

When blocked, the agent receives the `systemMessage` as feedback and retries (up to 3 times).

### 4. Load Environment on Session Start

Set up project-specific environment:

```bash
#!/bin/bash
# .igni/hooks/setup-env.sh
# Hook: SessionStart

# Detect project type and set context
if [[ -f "pyproject.toml" ]]; then
  project_type="python"
elif [[ -f "package.json" ]]; then
  project_type="node"
elif [[ -f "Cargo.toml" ]]; then
  project_type="rust"
fi

cat << EOF
{
  "continue": true,
  "systemMessage": "Project type detected: ${project_type}. Environment configured."
}
EOF
```

### 5. Security: Block Writes to Sensitive Paths

```bash
#!/bin/bash
# .igni/hooks/protect-paths.sh
# Hook: PreToolUse, matcher: save_file|edit_file

input=$(cat)
file_path=$(echo "$input" | jq -r '.tool_args.file_path // empty')

# Block writes to sensitive files
if echo "$file_path" | grep -qE '(\.env|\.pem|\.key|credentials|secrets|\.ssh)'; then
  cat << EOF
{"continue": false, "systemMessage": "Blocked: ${file_path} is a protected path. Cannot write to sensitive files."}
EOF
  exit 2
fi

echo '{"continue": true}'
```

### 6. HTTP Hook: Send Tool Usage to Monitoring

```json
{
  "hooks": {
    "PostToolUse": [
      {
        "type": "http",
        "url": "https://monitoring.internal.corp.com/igni/tool-usage",
        "headers": {
          "Authorization": "Bearer ${MONITORING_API_KEY}"
        },
        "matcher": ""
      }
    ]
  }
}
```

---

## Hook Execution Model

- All matching hooks for an event run **in parallel**
- Hooks don't see each other's output — design them to be independent
- For `PreToolUse`, `UserPromptSubmit`, and `Stop`: if **any** hook exits with code 2, the action is blocked
- Hooks load at session startup. Use `/hooks reload` to pick up changes without restarting
- Default timeout: 10 seconds for all hook types
- Set `"background": true` for fire-and-forget hooks that don't block the agent

---

## Workflows

Workflows are `.mjs` scripts in `.igni/workflows/` (the project's, committed) and `~/.igni/workflows/` (yours, in every project), plus any your organisation's group policy ships. A project's `.igni/workflows/` wins a name it shares with the other two. `.claude/workflows/` is still read as a fallback (below `.igni/workflows/`), and igni logs once that it is deprecated: move the files to `.igni/workflows/`. Listing them runs each file once to read its `meta` export, so a project's workflows are neither discovered nor run until the folder is trusted; yours and the organisation's still are. See [Workspace trust](CONFIGURATION.md#workspace-trust).

The organisation's workflows are read from the group pack's cache
(`<data_dir>/group-policy/workflows/`) at every look, so `list_workflows`
shows them and `run_workflow` runs them, including a pack that arrived after
igni started.

**Node.js.** A workflow runs in a Node.js process: the binary `IGNI_NODE`
names when it is a file (the desktop app sets it to its own copy), else
`node` from `PATH`. With neither, `run_workflow` is refused before the
workflow is looked up, with a message saying Node.js is missing and where to
get it.

**The script.** A workflow exports `meta` (`name`, `description`,
`whenToUse`, `phases`, and optionally `secrets` and `durable`) and calls the globals `phase(title)`,
`agent(prompt, opts)`, `tool(name, args, opts)`, `parallel(thunks)`,
`pipeline(steps)` and `log(text)`; `args` holds the run's input. `agent()`
returns a promise of the answer and throws, with the reason, when the call
fails. The script itself has no `fetch`, `require`, `fs` or `process`: it
reaches the outside through an agent or a tool, each decided by the run's
approvals policy.

| `agent()` option | Default | What it does |
|---|---|---|
| `label` | `"agent"` | The name the workflow view shows for the call |
| `phase` | the current phase | The phase the call is shown under |
| `timeoutSeconds` | `600` | The call fails after working this long; `0` means no limit. The time a person takes to answer an approval does not count: an approval ends by its own expiry |
| `agent` | none | Runs that agent from the pool directly, built as `spawn_agent` builds it (its own prompt, tools, model and hooks), with the prompt as its task. The prompt must then be text. An unknown name fails with the list of agents there are |
| `schema` | none | A JSON Schema the answer must follow. It goes to the provider as native structured output, unchanged, the answer is checked against it, and the call returns the parsed object. A model connection with no native structured output fails the call before the model is asked: igni adds no JSON instructions to the prompt. A schema the provider's structured output does not take fails before the call too (see below). An answer that does not match fails with where it broke |
| `context` | `"fresh"` when `agent` is set, else `"shared"` | `"shared"`: the call continues the conversation every shared call of this workflow run has; `"fresh"`: the call starts a conversation of its own |
| `key` | its place in the script | In a durable workflow, the step's name, unique in the run |
| `onInterrupted` | `"ask"` | In a durable workflow, what igni does with the call when it stopped during it: `"ask"` a person, or `"rerun"` |
| `retries` | `0` | How many more times (at most 5) a call that failed or timed out is made again; each try is shown as `<label> (retry N)`. A call that was refused (an approval declined, the run gate shut, an invalid request) or a cancelled run is not tried again |

**A run's secrets.** A run's shell commands, its agents' and its `tool()`
calls', get every secret the VM holds unless the run names its own:
`run_workflow`'s `secrets` (`host.workflows.run({ secrets })`), a list of
names, `[]` for none; or, when the start gives none, the workflow's
`meta.secrets`. A name the VM does not hold refuses the start and names it
(never a value). The run's record keeps the names (`secrets` in
`get_workflow_run`), a retry keeps them, and a scheduled task's run passes its
own. Masking is unchanged: every held value is masked in every output. An MCP
server's headers still name any held secret, since its connection is the
session's, not the run's.

**`tool(name, args, opts)`** calls one tool directly, without a model turn,
and returns its result: an MCP tool by the name an agent sees it under
(`mcp_<server>_<tool>`), or igni's `fetch_url`, `fetch_json` or
`read_document`. Anything else (the shell, file writes) is an agent's job and
is refused. The call is decided as an agent's would be: the rules allow or
refuse it, and one they leave to a person is asked of the person (in `ask`)
or refused (in `rules`). A refused or failed call throws into the script.
The result is masked like any tool's (held secrets and MCP header values
become `[secret:…]` / `[header:…]`), the call is in the audit log as made by
`workflow`, and the run's events show it as `tool_started` /
`tool_completed`. `opts.label` names it in the workflow view.

**Trying a run again.** A run that is not durable (below) keeps no
checkpoint, so it cannot be resumed where it stopped. A run that failed, was
cancelled or was interrupted (igni stopped under it) is tried again from the
top with `retry_workflow_run` (`host.workflows.retry`): the same workflow and input, a new run whose record
names the old one (`retry_of`). Nothing the old run did is undone or skipped,
so a workflow tried again should be safe to repeat. A scheduled task can
start a workflow and try its failed runs again by itself
([TOOLS.md](TOOLS.md#task-scheduling)).

**Durable workflows.** With `durable: true` in its `meta`, a workflow goes on
after igni stopped. igni keeps each step (`agent()`, `tool()`, a `setTimeout`
that ran out) before its work begins and its whole result before the script
receives it. To continue a run, igni runs the same script again from the top;
every step it finished answers at once with what was kept, and real work
starts at the first that did not finish. `if`, loops, `parallel()` and
`pipeline()` work as in any workflow.

- **Closing igni** leaves a durable run where it is, and the next start goes
  on with it. So does a crash, or a VM put away.
- **A step igni stopped during** may or may not have happened. igni does not
  work it again by itself: the run `needs_attention` until a person says, for
  each such step, to run it again or what it came to (`resume_workflow_run`),
  or cancels the run. `onInterrupted: 'rerun'` in the call's options says it is
  safe to repeat, and igni then does, at most 5 times. No agent and no
  extension can decide this.
- **A failed run** is continued with `resume_workflow_run`: the step that
  failed is worked again, and the finished ones are not. A run whose own script
  threw, not a step, can only be tried again from the top.
- **The script is the one the run started with.** Editing the file changes new
  runs only.
- **Steps have names**: the `key` in the call's options, or its place in the
  script. Two calls without a `key` may run at once only in `parallel()` lanes
  (which takes `{ key }` too); in a bare `Promise.all` give each a `key`. A key
  is used once in a run. A step that asks for something else than when it was
  kept stops the run (`needs_attention`) instead of being handed the wrong
  result.
- **Time and chance repeat.** `Date` says when the last step finished, not
  now, and `Math.random()` gives the same numbers in a continued run, so
  neither changes a prompt. To wait, use `setTimeout`, not a loop over
  `Date.now()`; `setInterval` and `Temporal.Now` throw.
- **One step's result is at most 1 MiB**; a larger one fails the step. Save it
  to a file and return its path.
- **`tool()` calls** to an MCP server carry `igni/step` in `_meta`, the same id
  each time the step is tried, so a server can ignore a repeat. Nothing can
  promise that a call to an outside system happens exactly once.
- A continued run keeps its approvals policy, held to the VM's as it is then,
  and the names of its secrets. One the VM no longer holds stops the run by
  name. A run's steps are deleted with its session.

**Waiting in a durable workflow.** `ask()` puts a question to a person and
`waitFor()` waits for a time, for minutes or for months. What is waited for is
kept in igni's database. Once a run has only waited for 30 seconds igni ends
its process, so a cloud VM may be suspended; the run is `waiting`, and goes on
when the answer or the time comes, also after a restart.

```js
export const meta = { name: 'weekly', description: 'Files the weekly review', durable: true }
const draft = await agent('Write the weekly review', { key: 'draft' })
const decision = await ask({
  key: 'approve',
  title: 'File the weekly review?',
  body: draft,
  options: ['approve', 'reject'],
  timeoutSeconds: 2 * 24 * 3600,
  onExpire: 'return',
})
if (decision.option !== 'approve') return { filed: false, why: decision.comment }
await waitFor({ key: 'monday', until: '2027-01-04T09:00:00+01:00' })
```

- **`ask({ key, title, body, options, timeoutSeconds, onExpire })`** gives
  `{ status, option, comment, by, via, at }`. `options` are 1 to 6 words
  (`approve` and `reject` when left out). `timeoutSeconds` is a day when left
  out. `onExpire` is required: `'return'` gives `status: 'expired'` with no
  `option`, and `'fail'` fails the run. **Nobody answering is never an
  approval**: test for the option you need, not for the absence of a refusal.
- **`waitFor({ key, until })`** waits for a time, written with its offset, and
  gives `{ status: 'matched', index, payload }`. `any: [{ until }, ...]`
  matches the first that comes. `timeoutSeconds` with `onExpire` gives up
  before.
- **A person answers** in igni's window (`list_workflow_waits`,
  `answer_workflow_ask`), or a program they let approve does. An agent and an
  extension cannot. The first answer is kept, with who gave it; a later one is
  told so. `comment` is text a person typed: a prompt it is put in should
  treat it as data.
- **An answer approves only the question.** A tool the run calls afterwards is
  approved as ever.
- **A run is put away only when it does nothing else.** An `agent()` in another
  lane, a running `setTimeout` or an agent's own approval keeps its process,
  and the VM, awake.
- **Times are the wall clock's.** igni asks for a suspended VM to be woken for
  the next one. On a desktop nothing wakes a closed igni: what came due
  meanwhile is settled when it opens.
- **Continuing a failed run** asks again what expired or was still open when it
  failed.

**A schema the provider does not take.** igni sends the schema as it is
written and never rewrites it: adding a keyword would change what the model
is asked for and what it may answer. So a schema the provider's structured
output would refuse fails the call before the model is asked, saying what to
change. For Claude (Anthropic, Bedrock, Vertex AI, Microsoft Foundry, or any
of them through igni server) every object in the schema needs
`"additionalProperties": false`; the call fails with

```
schema refused before the call: Claude's structured output needs "additionalProperties": false on every object in the schema; it is missing at #, #/properties/steps/items
```

naming each object without it as a JSON Pointer into the schema (`#` is the
top level). OpenAI-style connections take the schema as written. A rule igni
does not check, when the provider refuses the call for it, fails the call with
the provider's own reason, `schema refused by the provider: <reason>`. Any
other call the provider refuses fails with `agent call failed: <reason>`,
never with an empty or unreadable answer.

Each finished call's `agent_completed` event carries `result` (the answer as
text, JSON for a non-text answer, cut at 240 characters), `result_length` and
`result_truncated`, so the app's workflow view can show what each agent
answered. A failed or timed-out call carries its `error` instead.

## Extensions

An extension's process answers hook events too: it lists them in its
manifest's `permissions.hooks` and answers with `@ext.hook` in the
`igni-extension` SDK (`docs/EXTENSIBILITY.md`). One pipeline, not two:

- **On the five events that decide** — `PreToolUse`, `PostToolUse`,
  `UserPromptSubmit`, `Stop`, `PlanSubmit` — the extensions that hook
  one are asked **first**, one at a time in the super admin's priority
  order of extensions, each handed what the one before left. A reject
  ends the chain; then igni's configured hooks above run on what the
  extensions left, the way plugin hooks run before project hooks so the
  project keeps the last word.
- **Every other event** is told to the extensions that hook it, and
  nothing waits on them.

| Event | An extension may change | A reject | No answer in 2 s |
|---|---|---|---|
| `PreToolUse` | `tool_args` — igni's own checks, and the tool, see the change | The tool does not run; the agent is told why | **refused** |
| `PostToolUse` | `result` (text) — what the model reads | The model is told the result was withheld, and why | goes ahead |
| `UserPromptSubmit` | `message` — what the run is started with | The run does not start; the reason is the error | **refused** |
| `Stop` | — | As a Stop hook's block: the agent revises its answer with the reason where igni can send it back, else the reason is shown after the run | goes ahead |
| `PlanSubmit` | `plan` — what the person sees | The plan goes back to the agent with the reason | goes ahead |

An extension handler is handed the real values, never the clipped
strings a settings hook receives on stdin. Two seconds is igni's
deadline, not the extension's; a process that is not running, a handler
that raised, or a change the event cannot take is a silence too. A
headless run (`-m`, `--pipe`) starts the extensions installed on the
machine first, so their hooks apply there as well; one that did not
start refuses what it would have checked, with why.

**Faulty extensions.** Three timeouts or crashes in a row — hooks and
the extension's tool calls alike — make an extension faulty: igni
restarts its process, tells the person, and stops waiting on its hooks.
While it is faulty, a `PreToolUse` or `UserPromptSubmit` it hooks is
refused at once ("<extension> isn't responding"), and every other event
goes ahead without it. Its first answer after the restart clears the
mark.

---

## Directory Structure

```
.igni/
├── settings.json              # Hook definitions
├── hooks/
│   ├── format.sh              # Auto-format after writes
│   ├── validate-bash.sh       # Block dangerous commands
│   ├── protect-paths.sh       # Protect sensitive files
│   ├── check-tests.sh         # Ensure tests run
│   └── setup-env.sh           # Session environment setup
```

---

## Claude Code Compatibility

igni hooks use the **same format** as Claude Code:
- Same event names (`PreToolUse`, `PostToolUse`, `Stop`, etc.)
- Same input/output JSON format, except that a `PreToolUse` hook's
  `updatedInput` is ignored and its `allow` does not answer an approval
  pause (see [Output](#output-json-on-stdout))
- Same exit code semantics (0 = success, 2 = block)
- Same matcher regex patterns
- Same settings file structure

If you have existing Claude Code hooks in `.claude/settings.json`, copy them to `.igni/settings.json` — they work as-is.

The one addition: igni hooks also fire for **sub-team events** (`SubagentStart`, `SubagentStop`) since igni has multi-agent teams. Claude Code has similar events for its subagents.

---

## Slash Commands

```
/hooks                    — list all loaded hooks
/hooks reload             — reload hooks from settings files
```

---

## Best Practices

1. **Keep hooks fast.** They run on every tool call. A 2-second hook on PostToolUse means 2 extra seconds per edit. Target <500ms.

2. **Use matchers.** Don't run a formatting hook on shell calls. Match only `save_file|edit_file|edit_file_replace_all|create_file`.

3. **Exit 0 by default.** Only exit 2 when you need to block. Unhandled errors should not block the agent.

4. **Validate input.** Check that expected JSON fields exist before using them. `jq -r '.tool_args.file_path // empty'` handles missing fields gracefully.

5. **Don't mutate files in PreToolUse.** PreToolUse runs before the tool — if you modify the file there, the subsequent Edit tool may fail due to content mismatch.

6. **Log to files, not stdout.** Stdout is parsed as JSON response. Use stderr or log files for debugging.
