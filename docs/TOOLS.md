# Tools

igni leverages Agno's toolkit system to give agents capabilities. Each agent gets only the tools it needs — no more.

## Main team toolkit (shell-first)

> ⚠️ **Read this first.** The tool catalog is intentionally narrow and
> **shell-first** — `Bash` covers read / search / list / find, and only
> `Write` / `Edit` are dedicated file-mutation toolkits. There are **no
> `Read`, `Grep`, `Glob` or `LS` toolkits at all** — not on the main team,
> not in the registry, not available to sub-agents. They were removed
> because when the model had both `Read` and `Bash(cat)` available it picked
> inconsistently between them (v0.4.0, commit `7e50705`). Naming one of them
> in an agent's `tools:` frontmatter is not a no-op: it raises
> `Unknown tool: 'Read'` when the agent is built. This is a deliberate
> divergence from Claude Code's tool catalog; see `CLAUDE_CODE_PARITY.md`
> row 22. `ReadDocument` is not a general read tool: it reads only the
> document formats `cat` cannot show well (PDF, Office, OpenDocument, RTF,
> EPUB, email, notebooks, Apple iWork previews, and CSV/TSV as a table), and
> sends a plain-text file back to the shell.

The actual tool list registered on the main team at session boot:

| Tool Name | Agno Toolkit | Description |
|---|---|---|
| `Bash` | `IgniShellTools` (custom) | Non-blocking shell with process management. Handles read (`cat`), search (`rg`), list (`ls`/`find`), and arbitrary commands. |
| `Write` | `FileTools()` | Create/overwrite files. Kept as a dedicated toolkit because `heredoc` rewrites are fragile. |
| `Edit` | `IgniEditTools` (custom) | Targeted string-replacement editing. Kept dedicated because `sed` is fragile. |
| `Schedule` | `ScheduleTools` (custom) | Schedule tasks for later or recurring execution. |
| `NotebookEdit` | `NotebookTools` (custom) | Read and edit Jupyter notebook cells. |
| `ReadDocument` | `ReadDocumentTools` (custom) | Read a PDF, Office, OpenDocument, RTF, EPUB, email, notebook, iWork, CSV or TSV file as text (inside the project; anywhere in Auto mode); a vision model also sees PNG, JPEG, GIF and WebP images. |
| `WebSearch` | `DuckDuckGoTools` | Web search (when `permissions.web_search != "deny"`). Comes with igni-core: its `agno[ddg]` dependency brings the `ddgs` package the toolkit uses. |
| `WebFetch` | `WebTools` (custom) | Fetch and extract URL content (when `permissions.web_fetch != "deny"`). |
| `Orchestrate` | `OrchestrateTools` (custom) | Spawn sub-teams from the agent pool. |

### The complete catalog — what a `tools:` list may name

This is the whole set of registry tool names. There is nothing else: a name
not on this list raises `Unknown tool` when the agent is built.

| Tool Name | Requestable by sub-agents | Requestable by `create_agent` | Notes |
|---|---|---|---|
| `Write` | yes | yes | |
| `Edit` | yes | yes | |
| `Bash` | yes | yes | `BashOutput` is an accepted alias for the same toolkit |
| `Schedule` | yes | yes | Also appended automatically to every sub-agent that has any tools |
| `NotebookEdit` | yes | yes | |
| `ReadDocument` | yes | yes | Every bundled agent that has `Bash` declares it |
| `WebSearch` | yes | yes | |
| `WebFetch` | yes | yes | |
| `Visualize` | yes | **no** | Used by the bundled `visualizer` sub-agent; not offered to ephemeral agents |

Two names are accepted in a `tools:` list but are not registry toolkits —
they are pseudo-tools the agent builder wires up itself, so the registry
skips them silently: `Orchestrate` and `Knowledge`. `MCP:*` entries are
likewise passed through untouched, because MCP servers connect after the
registry is built.

The two lists differ because they are validated by different code.
Sub-agent `.md` frontmatter goes through `ToolRegistry.resolve`, which
accepts every catalog name. `create_agent` (the only way to make an
ephemeral agent: `/agents` has no `create` verb) goes through
`ToolRegistry.normalize_agno_names`, which validates against the smaller
*ephemeral-visible* set — that is where `Visualize` drops out.

### Hooks: matcher gotcha

Hook `matcher` strings are matched against the **internal tool function name**
(e.g. `run_shell_command`), not the friendly catalog name (`Bash`). A hook
with `"matcher": "Bash"` will never fire. Use the internal names:

| Friendly name | Matcher to use |
|---|---|
| `Bash` | `run_shell_command` |
| `Write` | `save_file` |
| `Edit` | `edit_file` / `edit_file_replace_all` / `create_file` |

Note `create_file` belongs to `Edit`, not `Write`. See [Hooks](HOOKS.md) for
the full matcher convention and the rest of the translation table.

---

## CodeIndex — an extension's tool

CodeIndex is an extension, not part of igni. Its extension runs the local
index — a Neo4j graph per commit, filled from the CodeIndex service — and
serves one agent-facing tool over MCP, `codeindex_cypher`, a **read-only**
Cypher query over that graph. Its manifest registers the tool with the
agent (`permissions.tools`), and while its index covers HEAD it overrides
the main prompt and some of igni's agents, edits others and plan mode, and
adds an agent of its own, `data-architect`.

Without it — or before its index covers HEAD — igni's agents search with
`Bash` (`rg` / `find` / `cat`). The tool's contract and the graph schema are
the extension's documentation (`igni__code-index`).

---

## File Operations

### Write (FileTools)

Write files on the local filesystem. `Write` is Agno's `FileTools` with
every capability except saving switched **off** at construction — there is
no read half and no list half to opt into. Reading and listing go through
`Bash` (`cat`, `ls`, `find`).

```python
from pathlib import Path

from agno.tools.file import FileTools

FileTools(
    base_dir=Path("/path/to/project"),
    enable_save_file=True,
    enable_read_file=False,
    enable_list_files=False,
    enable_search_files=False,
    enable_read_file_chunk=False,
    enable_replace_file_chunk=False,
    enable_search_content=False,
)
```

**Functions:** `save_file` — and only `save_file`.

### Edit (IgniEditTools)

Targeted string-replacement editing (inspired by Claude Code's Edit tool). Instead of rewriting entire files, it replaces specific text spans — producing minimal, reviewable diffs.

```python
from igni_core.tools.edit import IgniEditTools

# Performs old_string → new_string replacement
edit_tools = IgniEditTools(base_dir="/path/to/project")
```

**Functions:**
- `edit_file(file_path, old_string, new_string)` — replace a specific string in a file. `old_string` must appear exactly once.
- `edit_file_replace_all(file_path, old_string, new_string)` — replace all occurrences
- `create_file(file_path, content)` — create a new file

**Why custom?** Agno's built-in `FileTools.save_file` overwrites the entire file. For coding, targeted edits are safer — they produce smaller diffs, reduce merge conflicts, and are easier to review.

---

## Document Reading

### ReadDocument (ReadDocumentTools)

Reads a document the shell cannot show as text, with the same readers and
caps as an attached file (`core/documents/`), so the model sees one format
whichever way a document arrives. Plain-text and code files are not
documents: the tool says so and the model reads them with `Bash`.

```python
from igni_core.core.tools.read_document import ReadDocumentTools

ReadDocumentTools(base_dir="/path/to/project")
```

**Function:** `read_document(path, part="")`

- `path` — absolute, `~`-relative or relative to the project.
- `part` — optional range: `"21-40"`, `"21-"` or `"21"`. It counts PDF
  pages (an iWork preview's too), slides, workbook sheets, CSV/TSV rows,
  EPUB chapters, notebook cells, and the paragraphs of a Word, OpenDocument
  or RTF document or an email's body (a table counts as one).
  `"Sales!501-"` reads rows of one sheet of any workbook.

| Format | Extensions | Text | Cap |
|---|---|---|---|
| PDF | `.pdf` | each page under `--- Page n ---` | 100,000 characters |
| Excel | `.xlsx`, `.xlsm`, `.xls` | each sheet as a Markdown table under `--- Sheet: name ---` | 20 sheets, 500 rows a sheet |
| Word | `.docx` | headings as `#` lines, paragraphs, tables as Markdown | 100,000 characters |
| PowerPoint | `.pptx` | each slide under `--- Slide n ---`, with tables and speaker notes | 100 slides |
| OpenDocument text | `.odt` | as Word: `#` headings, paragraphs, lists, tables; footnotes and comments left out | 100,000 characters |
| OpenDocument spreadsheet | `.ods` | as Excel; repeated rows copied up to 2,000,000 cells, columns up to 16,384 | 20 sheets, 500 rows a sheet |
| OpenDocument presentation | `.odp` | as PowerPoint | 100 slides |
| RTF | `.rtf` | one paragraph a line; pictures, objects and field codes dropped | 20 MB file |
| EPUB | `.epub` | each spine chapter under `--- Chapter n ---`, headings and tables kept; scripts, styles and DRM-encrypted chapters dropped | 100,000 characters |
| Email | `.eml` | From/To/Cc/Date/Subject, `Attachments:` by name, type and size (never decoded), then the text body (an HTML-only body as text) | 50 MB file, 100 attachments listed, 4,000 characters a header |
| Jupyter | `.ipynb` | each cell under `--- Cell n (kind) ---`, text outputs under `Output:`; images and HTML left out with a note | 100,000 characters |
| Apple iWork | `.numbers`, `.pages`, `.key` (file or folder bundle) | the preview PDF inside (`QuickLook/Preview.pdf` or `preview.pdf`), with a note that it is a preview; without one, a note to export | as PDF |
| CSV / TSV | `.csv`, `.tsv` | one Markdown table | 500 rows |

The OpenDocument, EPUB and iWork readers open the zip behind the same guard
as Office files (300 MB unpacked, checked before anything unpacks) and read
no XML part over 64 MB, whatever its zip header claims. XML is parsed with
lxml with entity resolution, DTD loading and network access off, so an
external entity or a billion-laughs file is never expanded. Macros and
embedded objects are never opened or run. An email's attachments are listed
from their headers and encoded length; they are never decoded, in memory or
on disk.

Every format also stops at 100,000 characters and after 15 seconds. A cut
ends with the attachment's note plus the part to read next, for example
`[Rows truncated at 500 of 2000. To read on, call read_document with part="501-".]`.
An attached document that is cut ends with the same note, so the model can
read on with the tool.

The text sits inside the untrusted-output block, below a
`[Text extracted from <path> (<count>):]` line, exactly as an attached
document's does. Every refusal is a one-line note: plain text, a binary
format no reader claims, a legacy `.doc`/`.ppt`, an iWork file with no
preview, password-protected (Office, OpenDocument, `.xls`), too large, no
text layer, a missing file, a directory, a `part` that is not a range or
starts past the end, and a sheet the workbook lacks.

Formats outside igni-core stay outside it. For a binary format no reader
claims, and for `.doc`/`.ppt` (which need programs igni does not ship), the
note tells the model to propose writing a small reader for the format, with
its dependencies installed outside igni (a project virtual environment, for
example), and to ask the user first and install nothing until they agree.

**Images, for a model that can see.** When the calling agent's model is
flagged `vision: true` (a registry entry's `vision`, or igni server's
`multimodal` flag for a cloud model), a PNG, JPEG, GIF or WebP file is
returned as the image itself, labelled `[Image read from <path> (W×H px):]`:
inside the tool result for an `anthropic` model, and in the message after
the tool results for an `openai_like` one (Chat Completions takes no image
in a tool message). An image over 5 MB or 8000 px on a side is refused with
the too-large note. A vision model's copy of the tool description gains one
sentence saying images are read too. For a model without vision, igni's own
included, the tool's name, description and parameters are unchanged, and an
image path gets the "Could not read" note.

**Access.** Files inside the project (`base_dir`, which a worktree spawn
moves to its worktree) are read; links are followed before the check. In
Auto mode (`bypassPermissions`, `--auto-approve`) a file outside the project
is read too, decided per read from the session's mode at that moment; every
other mode — Ask, Strict, accept-edits, plan and `--read-only` — keeps reads
inside the project. The tool's own parameter text still says "Only files
inside the project are read": that is model-facing text, which is frozen.
A folder is refused unless it is an iWork bundle (`.numbers`, `.pages`,
`.key`), and a bundle's preview is read only if it stays inside the bundle
once links are followed.
Private keys, credential stores and igni's own settings (`config.yaml*`,
`config.yml*`, `settings*.json`, `credentials.json*` in a `.igni` or
`.ember` folder) are refused wherever they are. In the default mode it asks,
as a shell read does; an allow rule (`ReadDocument`, or `ReadDocument(reports/*)`
for its `path`) lets it run. Plan mode and `--read-only` run it, Bypass runs it
without its last check (a read of a key still asks), and a deny rule naming it
wins in every mode. `permissions.file_read` still governs nothing.

---

## Search

Search has no toolkit of its own. Content search, file-pattern matching and
directory listing are all `Bash`:

```
run_shell_command("rg -n 'def authenticate' src/")     # content search
run_shell_command("find src -name '*.py'")             # file patterns
run_shell_command("ls -la src/")                       # listing
```

This is the deliberate shell-first choice described at the top of this
document — the `GrepTools` / `GlobTools` toolkits this section used to
document do not exist in the codebase.

---

## Shell Execution

### Bash (IgniShellTools)

Non-blocking shell execution with background process management. Replaces Agno's built-in `ShellTools` with an implementation that handles long-running commands (servers, watchers) without blocking the agent.

```python
from igni_core.core.tools.shell import IgniShellTools

shell = IgniShellTools(base_dir="/path/to/project")
```

**Functions:**

- `run_shell_command(command, timeout?, background?, tail?)` — Run a command. `command` is a **single shell command string**. Short-lived commands block up to `timeout` seconds (default 7s). Long-running commands should use `background=True` to return immediately with a PID. If a foreground command exceeds the timeout, it is automatically backgrounded.
- `watch_process(pid, seconds?)` — Watch a background process for up to `seconds` (default 10, max 30) and return new output produced during that window. Call repeatedly to keep monitoring.
- `await_process(pid, timeout_seconds?)` — Sleep until a background process exits, then return its exit code, duration, and output tail. Use it when the next step depends on the result (a build, a test run, a migration); use `watch_process` to look in on something that is meant to keep running.
- `read_process_output(pid, tail?)` — Read the last `tail` lines of output from a background process.
- `stop_process(pid)` — Kill a background process and its children.
- `list_processes()` — List all running background processes with PID, command, and elapsed time.

**One string, not an argv list.** The parameter is `command: str`, and the
string is handed to `/bin/sh -c`. That is the whole point: the shell is what
gives the agent pipes (`|`), redirection (`>`, `2>&1`), chaining (`&&`,
`||`, `;`), `$VAR` expansion, `$(...)` substitution, globs, env-var prefixes
(`PATH=X cmd`), and builtins like `cd` and `export`. An argv list has no
shell to interpret any of that, so the tool's own docstring labels the list
form **Bad** and the string form **Good**:

```
run_shell_command("ls -la | wc -l")               # Good
run_shell_command("cd portal && npm run build")   # Good
run_shell_command(["ls", "-la"])                  # Bad — no shell, no pipes
```

A list that slips through is joined back into a string with spaces, which
silently mangles any argument containing a space — another reason to pass
the string yourself.

**Background processes:**

Servers and long-running commands should always use `background=True`:

```
run_shell_command("python -m uvicorn main:app", background=True)
```

The tool waits 3 seconds after starting to capture initial output (e.g. "Serving on port 8000" or crash errors), then returns the PID. Use `watch_process(pid)` to monitor and `stop_process(pid)` to stop.

**Cancellation:** When the user presses Escape, any active foreground process is killed immediately. Background processes survive cancellation — they're only cleaned up on session exit or explicit `stop_process`.

**Safety:** Commands are validated against blocked patterns and confirmation requirements. See [Configuration](CONFIGURATION.md) for details.

---

## Web Access

### WebSearch (DuckDuckGoTools)

Web search without API keys.

```python
from agno.tools.duckduckgo import DuckDuckGoTools

# backend="auto" is forced by the registry — the "duckduckgo" backend
# raises "No results found." on every query in ddgs 9.x.
web_search = DuckDuckGoTools(backend="auto")
```

**Functions:** `web_search(query)`, `search_news(query)`

These are the names Agno registers, and therefore the names to use in a
hook `matcher` and in a `requires_confirmation_tools` list. The toolkit has
never registered `duckduckgo_search` / `duckduckgo_news`; a confirmation
gate written against those names matched nothing and web search ran with no
approval prompt.

### WebFetch (WebTools)

Fetch and extract content from URLs.

```python
from igni_core.tools.web import WebTools

web_tools = WebTools()
```

**Functions:**
- `fetch_url(url)` — fetch URL content, extract text
- `fetch_json(url)` — fetch and parse JSON

---

## Python Execution

There is no `Python` toolkit. Python runs through `Bash` like anything else:

```
run_shell_command("python -m pytest tests/ -q")
run_shell_command("python -c 'import sys; print(sys.version)'")
```

This keeps one execution surface under one set of blocked-command and
confirmation rules, instead of a second interpreter that bypasses them.

---

## Notebook Editing

### NotebookEdit (NotebookTools)

Read and edit individual cells in Jupyter notebooks (`.ipynb`). Operates on the notebook's JSON structure directly -- no `nbformat` dependency required. Preserves all metadata, outputs, and formatting.

```python
from igni_core.core.tools.notebook import NotebookTools

notebook_tools = NotebookTools(base_dir="/path/to/project")
```

**Functions:**
- `notebook_read(file_path)` -- read a notebook and return a summary of all cells (index, type, line count, preview)
- `notebook_read_cell(file_path, cell_index)` -- read a specific cell's full source and outputs
- `notebook_edit_cell(file_path, cell_index, new_source)` -- replace a cell's source content (clears outputs for code cells)
- `notebook_add_cell(file_path, cell_index, cell_type, source)` -- insert a new cell at the given index (`-1` to append). `cell_type` is one of "code", "markdown", "raw".
- `notebook_remove_cell(file_path, cell_index)` -- remove a cell by index

---

## Git & GitHub

Git operations are handled via `IgniShellTools` with git/gh commands. The Git Agent wraps these with safety checks:

- **Pre-push confirmation** — always asks before pushing
- **Force-push protection** — warns and requires explicit confirmation
- **Destructive operation guards** — `reset --hard`, `clean -f`, `branch -D` require approval

---

## Knowledge Base

### Project documents

igni keeps no knowledge store of its own. Project documents — versioned,
with lineage, comments and their page — are the DocChain extension's
(`igni__docchain`): its archivist agent reads and writes them, and the
extension supplies the prompt text that teaches the main agent when to
delegate to it (`PROJECT_DOCUMENTS_*` anchors, shown only while it is
installed and READY).

---

## Task Scheduling

### Schedule (ScheduleTools)

Enables agents to schedule tasks for later or recurring execution. All agents with tools automatically get scheduling capabilities.

**Functions:**
- `schedule_task(description, when)` — schedule a task for later execution
- `list_scheduled_tasks(include_done?)` — check scheduled tasks and their status
- `cancel_scheduled_task(task_id)` — cancel a pending or recurring task

**Time formats:**
- One-shot: `"in 30 minutes"`, `"at 5pm"`, `"tomorrow"`, `"2026-12-25 14:00"`
- Recurring: `"daily"`, `"daily at 9am"`, `"hourly"`, `"every 2 hours"`, `"weekly"`
- Cron (`create_scheduled_task` only): `"0 9 * * 1-5"`

A clock time keeps the time of day it names and is placed at its next
occurrence: `"at 9am"` typed at 14:30 is tomorrow at 9:00, typed at 8:00 it
is today. A date written out is read as written. A task's time is a wall
time in its own IANA time zone (the person's, from the window's
`set_time_zone`, else the machine's), so daily and weekly tasks keep their
time across a DST change.

**Each run is a session of its own.** Every firing opens a new chat, titled
with the task's name and fire time, and runs the prompt there as a normal
streamed turn: you can watch it live and read it afterwards, and it never
touches the chat you have open. A run that pauses on an approval waits in its
session; answering it finishes the run, and one nobody answers gives up after
`scheduler.approval_wait_hours` (24) and says so there. A task keeps the
sessions of its last `scheduler.keep_runs` (30) runs.

**Each task has a run mode:** Ask (`default`), Auto (`bypassPermissions`) or
Strict (`dontAsk`), held at fire time to what the organisation allows. The
agent's tool and `/schedule` always create Ask; only the person, in igni's
window, changes it (`set_scheduled_task_mode`).

**Made by a program.** An app (through the host object model,
`host.scheduler.create/update/delete`) or any RPC client makes, changes and
deletes tasks with `create_scheduled_task`, `update_scheduled_task` and
`delete_scheduled_task`. These take more than the agent's tool does:

- `cron` — a five-field cron expression (`minute hour day month weekday`,
  e.g. `0 9 * * 1-5`), read in the task's time zone, in place of `when`.
  Ranges, lists, steps and month/day names work; when both day fields are
  set, a day matching either fires, as in cron.
- `workflow` and `workflow_args` — the task starts that workflow
  (`.igni/workflows/<name>.mjs`) in its run's session instead of a prompt.
  The run ends as the workflow does: its result, or why it failed. While a
  durable workflow waits for an answer or a time, or needs attention, the run
  is `waiting` and does not give up by itself; the next occurrence starts all
  the same. The
  workflow runs in the run's mode, like a prompt.
- `retries` (0–5) — a failed run is tried again a minute later, as a new
  occurrence of the same series that names the run it follows (`retry_of`,
  `attempt`). A run that gave up on its approval is not tried again, nor a
  cancelled task. A run igni stopped under (a restart) counts as failed, so
  it is tried again too.
- `secrets` — the only named secrets the task's runs get in their shell
  commands (a list of names; `[]` for none). Left out, a run gets every
  secret the VM holds, as before. Each run records the names it got (never a
  value); a retry and the next occurrence keep them, and a turn resumed after
  an approval is held to them too. A name the VM does not hold fails the run,
  saying which. For a workflow task, they are its workflow run's.
  `list_secret_names` lists the names the VM holds (never a value), for a
  form to choose from. In a cloud VM, igni tells igni server which tasks and
  workflows name which secrets (names only), so the portal can show each
  secret beside the jobs that use it.
- `permission_mode` — Ask or Strict. Auto stays the person's to set.

**Run now.** `run_scheduled_task` (`host.scheduler.run`) runs a stored task
once, straight away, as the scheduler would: in a session of its own, with the
task's workflow, secrets, mode and retries, and listed with its other runs. Its
own times do not change. It is refused while the task is already running.
`execute_scheduled_task` is a different call: it runs a given text in the
current session and knows nothing of a stored task.

**Configuration:**
```yaml
scheduler:
  poll_interval: 30         # seconds between checking for due tasks
  task_timeout: 300         # max seconds a run may work before it stops or pauses (5 min default)
  max_concurrent: 1         # bounded concurrency (sequential by default)
  approval_wait_hours: 24   # how long a run paused on an approval waits before it gives up
  keep_runs: 30             # a task keeps the sessions of its last N runs
```

Scheduled tasks run in the background via `SchedulerRunner` with bounded concurrency (`asyncio.Semaphore`) and per-task timeout (`asyncio.wait_for`). The `scheduler_started` and `scheduler_completed` pushes carry the run's `session_id`, `run_id`, `fired_at` and `outcome`; `get_scheduled_task_runs` lists a task's runs. In a cloud workspace, a person's due runs wait for the VM's sign-in instead of failing ([CLOUD.md](CLOUD.md)).

---

## In-Session Loops

### Loop (LoopTools)

The in-session loop primitive: the same prompt re-fires as the next user turn over and over until a cap is reached, the user types non-`/loop` input (treated as an interrupt), or the loop is explicitly stopped. Useful when the user describes work that repeats across turns — *"keep fixing failures until the suite passes"*, *"go through these one at a time"*, *"do X for each of A, B, C"* — without the user having to re-paste the prompt each time.

The same state (`session.pending_loop_prompt`) is reachable from two surfaces:

- **User-facing slash command** — `/loop <prompt>`, `/loop <N> <prompt>` (explicit cap), `/loop stop`, `/loop` (status). See [DEVELOPMENT.md](DEVELOPMENT.md) for the slash-command listing.
- **Agent-facing toolkit** — when the user describes the loop in plain language (*"keep going for each item"*), the agent calls `loop_start()` to arm the same state.

`LoopTools` is wired onto the main agent directly, not through the tool
registry — `Loop` is not a name a `tools:` list can request.

**Agent functions:**

- `loop_start(prompt, max_iterations=30)` — arm the loop. The first iteration fires automatically as the next agent turn. `max_iterations` is a safety cap; hard ceiling 200.
- `loop_stop()` — clear the pending prompt. The current turn finishes normally; no further iterations fire. Idempotent — safe to call when no loop is active.
- `loop_status()` — report whether a loop is active and how many iterations remain. Use when the user asks *"are we still looping?"*.
- `loop_resume()` — resume a loop whose state was restored from disk on startup but has not fired an iteration yet ("pick up where we left off").
- `loop_set_total(total)` — announce the real iteration count once known, so the panel renders `N / total`. Informational; it does not change the cap.

A sibling `LoopProgressTool` is wired alongside it, giving the agent a
per-loop scratchpad: `loop_progress_get`, `loop_progress_set`,
`loop_progress_list`, `loop_progress_delete`, `loop_progress_clear`.

**How a loop ends:**

| Trigger | Behavior |
|---|---|
| `max_iterations` hit | Loop stops; final turn completes normally. |
| `/loop stop` (user) | Pending prompt cleared at the next hook check. |
| `loop_stop()` (agent) | Same effect from inside an iteration. |
| Any non-`/loop` user input | Treated as an interrupt — the user took control back. |

Loops never run in the background. Each iteration is a real conversation turn, so iteration outputs stream into the same session and the agent sees the cumulative history. If the user wants persistent, durable recurring execution that survives the session closing, `/schedule` is the right primitive instead.

**Not to be confused with the in-turn `loop` skill.** Earlier versions of igni shipped a `loop` skill (`bundled_skills/loop`) for the *different* pattern of "apply this task to a list of items within a single turn." That skill was removed in `0885ec0` because its name collided with `/loop` and the patterns are unrelated. The slash command and toolkit described above are the only loop primitive now.

---

## Orchestration

### Orchestrate (OrchestrateTools)

Enables agents to spawn sub-teams at runtime. Any agent with `can_orchestrate: true` (the default) gets access to this tool.

```python
from igni_core.tools.orchestrate import OrchestrateTools

orchestrate = OrchestrateTools(pool=agent_pool, config=settings)
```

**Functions:**
- `spawn_team(task, agent_names, mode?)` — spawn a sub-team to handle a task. `agent_names` is a required comma-separated string of agent names. Mode defaults to "coordinate".
- `spawn_agent(task, agent_name)` — spawn a single agent for a focused sub-task.
- `create_agent(name, description, system_prompt, tools?)` — create an ephemeral agent with a custom system prompt (only available when `orchestration.generate_ephemeral` is enabled). `tools` is a comma-separated string and defaults to `"Write,Edit,Bash"`.

`create_agent` validates `tools` against the *ephemeral-visible* set and
refuses the whole call on any unknown name. That set is exactly:

```
Bash, BashOutput, Edit, NotebookEdit, Schedule, WebFetch, WebSearch, Write
```

`Visualize` is a real registry tool but is **not** on this
list — a sub-agent `.md` may name it, `create_agent` may not. Reading and
searching are not on it either, because they are not tools: they go through
`Bash` (`cat`, `rg`, `find`).

**Depth limits:** Configurable via `orchestration.max_nesting_depth` (default: 5) and `orchestration.max_total_agents` (default: 20). See [Security](SECURITY.md) for details.

---

## Custom Tools

You can add custom tools using Agno's `@tool` decorator:

```python
from agno.tools import tool

@tool(description="Run the project's test suite")
def run_tests(test_path: str = "") -> str:
    """Run tests, optionally filtering by path."""
    import subprocess
    cmd = ["pytest", "-v"]
    if test_path:
        cmd.append(test_path)
    result = subprocess.run(cmd, capture_output=True, text=True, cwd=project_dir)
    return result.stdout + result.stderr
```

Place custom tools in `~/.igni/tools/` or `.igni/tools/` for project-level tools. They're automatically discovered and available to agents.

Discovering a tool imports its file, which runs it, so a project's `.igni/tools/` is loaded only once the folder is trusted. In a cloud VM a project's tools (and its plugins', and a plugin the person installed) run in a process of the VM's unprivileged user rather than in igni's, with the same names, schemas and results; the organisation's tools still load in igni's process. The same goes for a project's `.lsp.json`, `.monitors.json` and plugins (`.igni/plugins/`, `.claude/plugins/`). See [Workspace trust](CONFIGURATION.md#workspace-trust).

---

## Plugins — Claude-Code-compatible bundles

A **plugin** is a directory that bundles skills, agents, hooks, MCP servers, and custom tools into a single distributable unit. Plugins built for Claude Code work in igni unchanged.

```text
my-plugin/
├── .claude-plugin/plugin.json    # required manifest
├── skills/<name>/SKILL.md        # → SkillPool, namespaced <plugin>:<name>
├── agents/<name>.md              # → AgentPool, namespaced <plugin>:<name>
├── hooks/hooks.json              # → HookLoader, prepended (project hooks run last)
├── .mcp.json                     # → MCPConfigLoader, servers prefixed <plugin>:<server>
└── tools/<name>.py               # → CustomToolkit, named custom_<plugin>_<name>
```

Discovery roots: `~/.claude/plugins/`, `~/.igni/plugins/`, `<project>/.claude/plugins/`, `<project>/.igni/plugins/`. Install via `/plugin install <git-url>` or `/plugin install @<marketplace>/<plugin>`. The `/plugins` slash command opens the client's panel for browsing, toggling, updating, and installing from registered marketplaces.

See [Plugins](PLUGINS.md) for the full guide.

---

## Tool Access by Built-in Agent

Each built-in agent's tools are declared in the `tools:` frontmatter of its
`.md` file. These are the shipped values, verbatim:

| Agent | Declared `tools:` |
|---|---|
| `explorer` | `WebFetch, WebSearch, Bash, ReadDocument` |
| `architect` | `WebSearch, Bash, ReadDocument` |
| `plan_researcher` | `Bash, WebFetch, WebSearch, ReadDocument` |
| `editor` | `Write, Edit, Bash, ReadDocument` |
| `docs` | `Write, Edit, Bash, ReadDocument` |
| `qa` | `Write, Edit, Bash, ReadDocument` |
| `simplifier` | `Edit, Bash, ReadDocument` |
| `debugger` | `Edit, Bash, ReadDocument` |
| `reviewer` | `WebFetch, WebSearch, Bash, ReadDocument` |
| `security` | `WebSearch, Bash, ReadDocument` |
| `visualizer` | `Visualize` |

Every one of them reaches files through `Bash` — none names a read, grep,
glob or list toolkit, because none exists. Each one with `Bash` also has
`ReadDocument`, for the document files `cat` cannot show. `visualizer` is the only one
holding `Visualize`. (CodeIndex's `data-architect` reaches its tool through
the extension's MCP server — `mcp_servers: [ext:igni.codeindex]`.)

An extension may override one of these agents, or edit it section by section
(`contributes.prompt`): CodeIndex does both, with versions that use its
index, while its index covers HEAD.

Two toolkits are appended at build time and so appear on no agent's list:
`Schedule` (added to every sub-agent that has any tools at all) and the
knowledge toolkit (added whenever a knowledge manager is configured).

Since agents are `.md` files, you can change any agent's tools by editing its definition or overriding it in `.igni/agents/`. A name outside the catalog above is not silently dropped — it raises `Unknown tool` when the agent is built.
