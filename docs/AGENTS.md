# Agents

igni takes a **definition-driven, dynamic** approach to agents. There are no hardcoded agent hierarchies or fixed teams. Instead:

1. Agents are **defined as `.md` files** with YAML frontmatter
2. All agent definitions form an **agent pool**
3. An **Orchestrator** analyzes each task and **dynamically assembles a team** from the pool
4. The Orchestrator picks the **team mode** (Route, Coordinate, Broadcast, Tasks) that best fits the task
5. Users can **drop new `.md` files** into the `agents/` folder — they're automatically included in the pool

```
User Message
    │
    ▼
┌──────────────┐       ┌───────────────────────────────┐
│ Orchestrator │──────▶│        Agent Pool             │
│              │       │                               │
│ • Analyzes   │       │  explorer.md    architect.md  │
│   the task   │       │  editor.md      reviewer.md   │
│ • Selects    │       │  simplifier.md  security.md   │
│   agents     │       │  qa.md          debugger.md   │
│ • Picks team │       │  docs.md                      │
│   mode       │       │  (+ extensions' agents)       │
│              │       │  your-custom-agent.md         │
│              │       └───────────────────────────────┘
│              │
│              │──────▶ Assembles Team dynamically
│              │        (mode: coordinate | route | tasks | broadcast)
└──────────────┘
         │
         ▼
    Team executes task
         │
         ▼
    Response to user
```

---

## Agent Definition Format

Agent `.md` files use **the same format as Claude Code** — YAML frontmatter with `name`, `description`, `tools`, `model`, plus the markdown body as the system prompt. Claude Code agent files work in igni out of the box. igni extends the format with optional fields for orchestration.

### Claude Code Compatible (works in both)

```markdown
---
name: code-explorer
description: Deeply analyzes existing codebase features by tracing execution paths, mapping architecture layers, and documenting dependencies
tools: Bash, WebFetch, WebSearch
color: yellow
---

You are an expert code analyst specializing in tracing and understanding feature implementations across codebases.

## Core Mission
Provide a complete understanding of how a specific feature works by tracing its implementation from entry points to data storage.
```

### With igni extensions

```markdown
---
name: code-explorer
description: Deeply analyzes existing codebase features by tracing execution paths, mapping architecture layers, and documenting dependencies
tools: Bash, WebFetch, WebSearch
color: yellow

# igni extensions (ignored by Claude Code, used by igni)
reasoning: false
tags:
  - search
  - read-only
  - exploration
can_orchestrate: false   # advisory today — see the field table; nothing gates on it yet
---

You are an expert code analyst...
```

### Frontmatter Fields

**Claude Code compatible fields:**

| Field | Type | Required | Description |
|---|---|---|---|
| `name` | string | yes | Unique identifier for this agent |
| `description` | string | yes | What this agent does — the Orchestrator reads this to decide when to use it |
| `tools` | string/list | no | Comma-separated string or YAML list. Uses Claude Code tool names (`Read`, `Write`, `Edit`, `Bash`, etc.) |
| `model` | string | no | Model ID (`igni-1.0-27b`, or any other id your igni server's catalogue offers) or any Agno-supported model. Defaults to config default |
| `color` | string | no | UI color for this agent (`yellow`, `red`, `green`, `blue`, etc.) |

**igni extensions** (ignored by Claude Code if the file is used there):

| Field | Type | Required | Description |
|---|---|---|---|
| `reasoning` | bool | no | Enable Agno's chain-of-thought reasoning. Default: `false` |
| `reasoning_min_steps` | int | no | Min reasoning steps (when reasoning=true). Default: `1` |
| `reasoning_max_steps` | int | no | Max reasoning steps (when reasoning=true). Default: `10` |
| `tags` | list | no | Semantic tags that help the Orchestrator understand capabilities |
| `mcp_servers` | list or `none` | no | MCP servers this agent can access (by name from `.mcp.json`); empty means all, `none` means none |
| `max_turns` | int | no | Maximum conversation turns. Default: unlimited |
| `temperature` | float | no | Model temperature. Default: model default |
| `max_tokens` | int | no | Output-token limit for this agent's model, over the registry entry's. Default: the entry's (see [Registry Entry Fields](CONFIGURATION.md#registry-entry-fields)) |
| `can_orchestrate` | bool | no | Whether this agent, when started with `spawn_agent`, gets its own `spawn_agent` / `spawn_team` one level down, up to `orchestration.max_nesting_depth` ([Recursive Nesting](#recursive-nesting-agents-that-build-teams)). Default: `true` |

### Tool Names

A `tools:` entry is a **registry name**, and these are all of them. Anything else
fails to resolve, which is silent — the agent simply does not get that tool.

| Registry name | Toolkit | Functions the model sees | Requestable in `tools:` |
|---|---|---|---|
| `Write` | `FileTools` | `save_file` | yes |
| `Edit` | `IgniEditTools` | `create_file`, `edit_file`, `edit_file_replace_all` | yes |
| `Bash` (alias `BashOutput`) | `IgniShellTools` | `run_shell_command` | yes |
| `WebSearch` | `DuckDuckGoTools` | `web_search`, `search_news` | yes |
| `WebFetch` | `WebTools` | `fetch_url`, `fetch_json` | yes |
| `Schedule` | `ScheduleTools` | `schedule_task`, `list_scheduled_tasks`, `cancel_scheduled_task` | yes |
| `NotebookEdit` | `NotebookTools` | `notebook_read`, `notebook_read_cell`, `notebook_add_cell`, `notebook_edit_cell`, `notebook_remove_cell` | yes |
| `ReadDocument` | `ReadDocumentTools` | `read_document` | yes |
| `Visualize` | `VisualizeTools` | (UI payload) | no — main agent only |
| `mcp_<server>_<tool>` | `MCPTools` | per server | via `.mcp.json`, not `tools:` |

**Reading files is `Bash`.** There is no `Read` tool. igni builds agno's
`FileTools` with `enable_read_file=False` and its siblings off, keeping only
`save_file`, so a file is read with `run_shell_command "cat <path>"`. The same
goes for search: no `Grep`, no `Glob`, no `LS` — those are `rg`, shell globs and
`ls` through `Bash`. `ReadDocument` is the one exception, and only for what `cat`
cannot show: PDF, Office, OpenDocument, RTF, EPUB, email, notebook and Apple
iWork files, and CSV/TSV as a table
([TOOLS.md](TOOLS.md#readdocument-readdocumenttools)).

This section previously listed `Read`, `Grep`, `Glob`, `LS`, `NotebookRead`,
`TodoWrite`, `KillShell` and `Python`, and said igni "uses the same tool names as
Claude Code" with agent files "fully cross-compatible". None of those eight names
resolve, and the example agent files above used four of them, so anyone following
this page wrote an agent whose entire `tools:` list was ignored.

Drop a Claude Code agent file into `.igni/agents/` and its `tools:` line will
**not** carry over — the names differ. Translate reads and searches to `Bash`,
and keep `Write`, `Edit`, `WebFetch` and `WebSearch`, which do match.

Note that `can_orchestrate: false` does not restrict anything at present — see the field table above. Sub-agents cannot spawn sub-teams either way.

---

## Agent Pool

By default, the agent pool loads from **igni directories only**:

| Scope | Location | Format |
|---|---|---|
| Project | `.igni/agents/` (committed) | `.md` with YAML frontmatter |
| Project | `.igni/agents.local/` (yours; ignored by `.igni/.gitignore`) | `.md` with YAML frontmatter |
| Global | `~/.igni/agents/` | `.md` with YAML frontmatter |
| Ephemeral | `.igni/agents.tmp/` (session-scoped; ignored by `.igni/.gitignore`) | `.md` with YAML frontmatter |

> **Built-in agents** are copied from the package into `.igni/agents/` on first project init (checksum-merged on subsequent runs). They appear as project-level agents.

**Merging rule:** All agents are combined into one pool. The only conflict is when two agents share the same `name` — in that case, **project-level always wins over global**. Agents with different names never conflict — they all coexist in the pool.

### Cross-Tool Support (on by default)

Cross-tool support is enabled by default. igni scans Claude Code's agent directories automatically. Codex agent definitions (`AGENTS.md`, `.codex/`, `~/.codex/`) are not read. To disable, set `agents.cross_tool_support: false`.

Additional directories scanned:

| Scope | Location | Source | Format |
|---|---|---|---|
| Project | `.claude/agents/` | Claude Code | `.md` with YAML frontmatter (native) |
| Global | `~/.claude/agents/` | Claude Code | `.md` with YAML frontmatter (native) |

Within the same scope, igni directories take precedence over Claude Code's.

**Cross-tool compatibility:**

- **Claude Code agents** — loaded natively. Same `.md` + YAML frontmatter format. No conversion needed.
- **igni agents** — native format. Claude Code compatible fields + igni extensions (tags, reasoning, can_orchestrate).

If you're coming from Claude Code, your existing agents are picked up automatically — zero migration. See [Migration](MIGRATION.md) for details.

### Built-in Agents

igni ships with foundational agents in Claude Code compatible format plus igni extensions. Override or extend them freely.

**explorer.md** — Read-only codebase search and analysis.
```yaml
tools: Bash, WebFetch, WebSearch, ReadDocument
tags: [search, read-only, exploration]
```

**architect.md** — Designs component architecture, data flows, and interfaces.
```yaml
tools: Bash, WebSearch, ReadDocument
tags: [architecture, design, read-only]
```

**editor.md** — Creates and modifies files. Can spawn sub-teams for exploration or review.
```yaml
tools: Write, Edit, Bash, ReadDocument
tags: [coding, editing, file-write]
```

**simplifier.md** — Post-edit code polish, dead code removal, complexity reduction.
```yaml
tools: Edit, Bash, ReadDocument
tags: [quality, refactoring, simplification]
```

**reviewer.md** — Reviews code for bugs, security issues, and style compliance.
```yaml
tools: Bash, WebFetch, WebSearch, ReadDocument
color: red
tags: [review, quality, read-only]
```

**security.md** — Vulnerability analysis, OWASP Top 10, auth and input validation review.
```yaml
tools: Bash, WebSearch, ReadDocument
tags: [security, audit, vulnerabilities, read-only]
```

**qa.md** — Test generation, test quality review, and coverage gap analysis.
```yaml
tools: Write, Edit, Bash, ReadDocument
tags: [testing, qa, coverage]
```

**debugger.md** — Bug diagnosis, stack trace analysis, root cause finding.
```yaml
tools: Edit, Bash, ReadDocument
tags: [debugging, diagnostics, bug-fix]
```

> **Note:** Git operations (commits, branches, PRs, force-push safety) are handled by **editor.md**'s built-in safety protocol — there is no separate `git.md` agent.
**docs.md** — Documentation writing and updates.
```yaml
tools: Bash, Write, Edit, ReadDocument
tags: [documentation, writing, docs]
```

**plan_researcher.md** — Spawned by `enter_plan_mode`: researches the codebase read-only and reports findings and a proposed plan, which the main agent turns into the plan the person reviews.
```yaml
tools: Bash, WebFetch, WebSearch, ReadDocument
```

**visualizer.md** — Renders data the caller hands over as UI (charts, tables, cards) through the `Visualize` tool. Other agents delegate to it.
```yaml
tools: Visualize
```

None of the bundled agents turns on `reasoning`; set `reasoning: true` in your own copy to turn it on.

---

## The Orchestrator

The Orchestrator is the only "hardcoded" component. It's a meta-agent that:

1. **Reads the agent pool** — knows every agent's name, description, tools, and tags
2. **Analyzes the user's message** — determines intent, complexity, and required capabilities
3. **Selects agents** — picks the minimal set of agents needed for the task
4. **Chooses a team mode** — picks the Agno team interaction mode that fits best
5. **Assembles and runs the team** — creates the team on-the-fly, executes, returns results

```python
# Simplified orchestrator logic
class Orchestrator:
    def __init__(self, agent_pool: AgentPool, config: Settings):
        self.pool = agent_pool
        self.planner = Agent(
            model=get_model(config.models.default),
            reasoning=True,
            instructions=[ORCHESTRATOR_SYSTEM_PROMPT],
            output_schema=TeamPlan,  # structured output
        )

    async def handle(self, message: str, context: ConversationContext) -> Response:
        # Step 1: Analyze the task and decide on a team
        plan: TeamPlan = await self.planner.arun(
            f"Agent pool:\n{agent_catalog(self.pool.list_agents())}\n\n"
            f"Conversation context:\n{context.summary()}\n\n"
            f"User message: {message}"
        )

        # Step 2: Build the team dynamically
        agents = [self.pool.get(name) for name in plan.agent_names]
        team = Team(
            name=plan.team_name,
            mode=plan.team_mode,   # route | coordinate | broadcast | tasks
            members=agents,
            instructions=plan.team_instructions,
        )

        # Step 3: Execute
        return await team.arun(message, stream=True)
```

### TeamPlan (Structured Output)

The Orchestrator's decision is a structured object:

```python
class TeamPlan(BaseModel):
    """The Orchestrator's decision on how to handle a task."""

    team_name: str                          # descriptive name for this team
    team_mode: Literal[
        "route", "coordinate", "broadcast", "tasks"
    ]                                       # Agno team mode
    agent_names: list[str]                  # agents to include
    team_instructions: list[str]            # dynamic instructions for the team leader
    reasoning: str                          # why this configuration was chosen
```

### Team Mode Selection

The Orchestrator chooses the mode based on task characteristics:

| Mode | When Used | Example Tasks |
|---|---|---|
| **route** | Single-capability task, one agent is clearly best | "What does this function do?", "Commit my changes" |
| **coordinate** | Multi-step task requiring different capabilities | "Add an API endpoint with tests", "Refactor auth and update docs" |
| **broadcast** | Need multiple independent perspectives | "Review this PR from security, performance, and correctness angles" |
| **tasks** | Autonomous multi-step goal with iteration | "Migrate the entire test suite from unittest to pytest" |

**Single-agent shortcut:** When the Orchestrator determines only one agent is needed, it skips team creation entirely and runs the agent directly. This keeps simple interactions fast and cheap.

### Orchestrator System Prompt (Summary)

The Orchestrator's system prompt tells it:

- The full agent pool with descriptions, tools, and tags
- The current conversation context (what's been discussed, what files are open)
- Guidelines for mode selection:
  - Prefer `route` for simple, single-purpose tasks (lowest overhead)
  - Use `coordinate` when the task requires multiple capabilities in sequence
  - Use `broadcast` when independent parallel perspectives add value
  - Use `tasks` only for large autonomous goals
- Minimize team size — don't include agents that won't contribute
- Consider conversation history — if the user has been working with the editor, the editor likely needs to continue

---

## Recursive Nesting: Agents That Build Teams

An agent igni starts with `spawn_agent` gets its own `spawn_agent` / `spawn_team` when its definition says `can_orchestrate: true` — the default, and seven of the eleven bundled agents set it (architect, docs, editor, explorer, qa, reviewer, security). It can then delegate one level further down, and so on, up to `orchestration.max_nesting_depth` levels (default 5); at the last level the spawn tools are withheld rather than refused. `orchestration.max_total_agents` (default 20) caps the agents one run may start, at every level together. Members of a team started with `spawn_team` are copies from the pool and get no spawn tools of their own. Set `can_orchestrate: false` on an agent that should never delegate.

```
Orchestrator
    │
    ▼
┌─────────────────────────────┐
│  Team (coordinate)          │
│                             │
│  ┌─────────┐  ┌──────────┐  │
│  │ Planner │  │ Editor   │  │
│  │         │  │ (can_    │  │
│  │         │  │ orchestr)│  │
│  └─────────┘  └─────┬────┘  │
│                     │       │
└─────────────────────┼───────┘
                      │ Editor decides it needs help
                      ▼
               ┌──────────────────────────┐
               │  Sub-team (coordinate)   │
               │                          │
               │  ┌──────────┐ ┌────────┐ │
               │  │ Explorer │ │Reviewer│ │
               │  └──────────┘ └───┬────┘ │
               │                   │      │
               └───────────────────┼──────┘
                                   │ Reviewer spawns its own team...
                                   ▼
                                  ...
```

### How It Works

By default, every agent gets the `orchestrate` tool. This tool provides two functions:

**`spawn_team(task, agent_names, mode)`** — Create and run a sub-team for a specific subtask:

```
Agent calls: spawn_team(
    task="Find all usages of deprecated API and assess impact",
    agent_names=["explorer", "reviewer"],
    mode="coordinate"
)
```

The sub-team executes autonomously and returns its result to the parent agent.

**`spawn_agent(task, agent_name)`** — Simpler: run a single agent from the pool on a subtask:

```
Agent calls: spawn_agent(
    task="Search for all files importing the old auth module",
    agent_name="explorer"
)
```

### When Agents Should Nest

Agents don't need to be told *when* to spawn sub-teams — they decide based on the task. An editor agent mid-way through a complex refactor might realize it needs to explore unfamiliar parts of the codebase, so it spawns an explorer sub-team. A reviewer might spawn a security-auditor for a specific concern.

The key insight: **the agent closest to the problem is best positioned to decide if it needs help.**

### Safety: Depth Limits

Nesting is bounded; these safeguards prevent runaway recursion:

| Safeguard | Default | Configurable |
|---|---|---|
| `max_nesting_depth` | 5 | Yes, in config |
| `max_total_agents` | 20 per request | Yes, in config |
| `sub_team_timeout` | 1800 seconds | Yes, in config |

At the last level an agent gets no spawn tools, so it proceeds without sub-teams; past `max_total_agents` a spawn is refused with a message saying so. These are guardrails, not hard constraints — adjust them in `config.yaml`:

```yaml
orchestration:
  max_nesting_depth: 10
  max_total_agents: 50
  sub_team_timeout: 300
```

### When a spawn asks, fails or is cut off

- **Approvals.** A spawned agent or team member that needs an approval
  pauses, and its question reaches the person like the main agent's. A
  team whose members pause together sends one approval request carrying
  all their questions. While anything waits on a person, the turn's clock
  (`limits.max_turn_seconds`) and the spawn's own `sub_team_timeout` stop,
  and its parents' with it; they restart only when the last overlapping
  wait ends, so time spent answering never cuts a spawn off.
- **Switching to Auto.** Changing the permission mode settles every
  approval already waiting under the new mode, the main agent's and every
  sub-agent's: what the mode allows is confirmed and the run goes on, as if
  the person had answered; what it refuses or would still ask about stays.
  A question asking for the person's input, and a safety check's question,
  are never touched, and Bypass's last check still judges each call as it
  runs.
- **Failures.** A spawn whose run was cancelled, or that ended still
  paused, is a failed spawn, not an answer: the parent gets the
  "Error running sub-agent" result, the card ends as an error, and the
  spawn's audit entry records it. A team member whose run failed — streamed
  or not, a provider refusing the request included — is reported the same
  way, its card started and ended as an error with the reason.
- **Broadcast teams** answer with the leader's text and each member's
  answer under the header a `spawn_agent` result uses.
- **Cut off and restarts.** A spawn cut off by a cancel, the turn's clock
  or its own timeout closes its card with the reason. A spawn or team that
  paused answers with everything it streamed, before and after the pause;
  one continued after igni restarted keeps its card and what it wrote
  before the pause, and one the backend lost while continuing answers with
  what its stored run holds, followed by the interrupted note. Nothing is
  run again.

### Example: Editor That Orchestrates

```markdown
---
name: editor
description: Creates and modifies code files with minimal focused changes. Can spawn sub-teams for exploration or review when the task requires it.
tools: Write, Edit, Bash
color: blue

# igni extensions
tags: [coding, editing, file-write]
# can_orchestrate is true by default — this agent can spawn sub-teams
---

You create and modify code. Make minimal, focused changes.

## Sub-teams
You can spawn sub-teams when you need help:
- Spawn an explorer if you need to understand unfamiliar code before editing
- Spawn a reviewer after making complex changes to validate your work
- Spawn specialist agents (database, security) when the task touches their domain

Only spawn sub-teams when genuinely needed. For simple tasks, just do the work yourself.
```

---

## Ephemeral Agents: Generated On-the-Fly

Sometimes no agent in the pool fits the task. Instead of forcing a generic agent, the Orchestrator can **generate a new agent definition on the fly** — tailored to the specific task, with the right tools, model, and system prompt.

These are **ephemeral agents** — they exist only for the duration of the task (or session). They live in a `.igni/agents.tmp/` directory that is:
- **Not in git** — `.igni/.gitignore` ignores it
- **Session-scoped** — cleaned up when the session ends (or kept if the user promotes them)
- **Visible** — the user can see and inspect them like any other `.md` file

```
Orchestrator analyzes task
    │
    ├── Pool has a good fit?  → use it
    │
    └── No good fit?  → generate ephemeral agent
                            │
                            ▼
                    ┌──────────────────────────┐
                    │ Write to                 │
                    │ .igni/                   │
                    │   agents.tmp/            │
                    │     terraform-migrator.md│
                    └──────────────────────────┘
                            │
                            ▼
                    Agent joins the pool
                    for this session
```

### How It Works

The Orchestrator's `TeamPlan` output includes an optional `ephemeral_agents` field:

```python
class TeamPlan(BaseModel):
    team_name: str
    team_mode: Literal["single", "route", "coordinate", "broadcast", "tasks"]
    agent_names: list[str]
    team_instructions: list[str]
    reasoning: str
    ephemeral_agents: list[EphemeralAgent] = []  # NEW

class EphemeralAgent(BaseModel):
    """An agent generated on-the-fly for a specific task."""
    filename: str         # e.g., "terraform-migrator.md"
    name: str
    description: str
    tools: Bash
    model: str
    tags: list[str]
    system_prompt: str
    reasoning: str        # why this agent was generated
```

When the Orchestrator decides to generate an ephemeral agent, it:
1. Writes the `.md` file to `.igni/agents.tmp/` (the `create_agent` tool)
2. Loads it into the pool
3. Includes it in the team for the current task

### Example

**User:** "Migrate our Terraform configs from AWS provider v4 to v5"

No built-in agent knows Terraform. The Orchestrator generates:

```markdown
---
name: terraform-migrator
description: Migrates Terraform configurations from AWS provider v4 to v5, handling breaking changes and deprecated resources
tools: Write, Edit, Bash
color: orange

tags: [terraform, infrastructure, migration]
ephemeral: true
---

You are a Terraform migration specialist. Your task is to migrate AWS provider v4 configurations to v5.

## Key v4 → v5 Breaking Changes
- `aws_s3_bucket` resource split into multiple resources
- `aws_instance` attribute renames
- Provider-level `default_tags` behavior changes
- State migration requirements for split resources

## Process
1. Find all .tf files
2. Identify v4-specific patterns
3. Apply v5 equivalents
4. Update provider version constraints
5. Run `terraform validate` after changes

## Safety
- Never run `terraform apply` without user confirmation
- Always show a plan of changes before executing
- Back up state files before any state migration
```

### The lifecycle: create, promote, discard

```
create  ──►  .igni/agents.tmp/<name>.md       not in git, this session only
   │
   ├── promote --project  ──►  .igni/agents/<name>.md        committed, the team's
   ├── promote --personal ──►  .igni/agents.local/<name>.md  not in git, yours only
   └── discard            ──►  deleted
```

1. **Create.** The orchestrator's `create_agent` tool writes the agent to
   `.igni/agents.tmp/`. `.igni/.gitignore` keeps that directory out of git, and
   the agent is removed when the session ends (`orchestration.auto_cleanup`)
   unless you keep it.
2. **Promote it for the project** — `/agents promote <name>` or
   `/agents promote <name> --project`, or **Keep** in the Agents panel. It
   moves to `.igni/agents/`, which is committed: the next `git commit` shares
   it with everyone on the project.
3. **Or keep it for yourself** — `/agents promote <name> --personal`, or
   **Keep for me** in the panel. It moves to `.igni/agents.local/`, which
   `.igni/.gitignore` keeps out of git; it loads in your sessions on this
   project only.
4. **Or discard it** — `/agents discard <name>`, or **Discard** in the panel.

Promote does not replace a file already at the destination — an agent of the
same file name the team already has — and says so instead.

```
/agents                              # open the Agents panel; ephemeral ones are marked
/agents promote <name> [--project]   # keep it, shared through git (the default)
/agents promote <name> --personal    # keep it, yours only
/agents discard <name>               # delete an ephemeral agent
/agents ephemeral                    # list only ephemeral agents
```

### Configuration

```yaml
# .igni/config.yaml
orchestration:
  generate_ephemeral: true     # Allow Orchestrator to generate agents on-the-fly
  max_ephemeral_per_session: 5 # Limit per session
  auto_cleanup: true           # Delete ephemeral agents when session ends
```

---

## Dynamic Behavior Examples

### Example 1: Simple question

**User:** "What does the `authenticate` middleware do?"

**Orchestrator decides:**
```json
{
  "team_mode": "route",
  "agent_names": ["explorer"],
  "reasoning": "Single read-only question about existing code. Explorer is sufficient."
}
```

Result: Explorer agent searches and reads code, returns explanation. Fast, cheap.

### Example 2: Multi-step coding task

**User:** "Add rate limiting to the /api/users endpoint with Redis, and add tests"

**Orchestrator decides:**
```json
{
  "team_mode": "coordinate",
  "agent_names": ["architect", "editor", "qa", "security"],
  "reasoning": "Multi-step task: needs architecture design (new dependency, multiple files), implementation, test generation, and security review for the new endpoint."
}
```

Result: Planner designs approach → Editor implements → Reviewer checks. All coordinated by the team leader.

### Example 3: Comprehensive code review

**User:** "Review this PR thoroughly"

**Orchestrator decides:**
```json
{
  "team_mode": "broadcast",
  "agent_names": ["reviewer", "security"],
  "reasoning": "PR review benefits from independent parallel analysis. Reviewer checks code quality, Security analyzes for vulnerabilities. Broadcast gives independent perspectives."
}
```

Result: Both agents analyze the PR independently, leader synthesizes findings.

### Example 4: Large migration

**User:** "Convert all class components to functional components with hooks"

**Orchestrator decides:**
```json
{
  "team_mode": "tasks",
  "agent_names": ["explorer", "editor", "reviewer"],
  "reasoning": "Large autonomous goal requiring iteration. Tasks mode will decompose into per-file conversions, execute each, and track progress."
}
```

Result: Team autonomously finds all class components, converts them one by one, reviews each change.

### Example 5: Agent spawns a sub-team (recursive nesting)

**User:** "Refactor the payment module to use the strategy pattern"

**Orchestrator decides:**
```json
{
  "team_mode": "coordinate",
  "agent_names": ["planner", "editor"],
  "reasoning": "Refactoring needs a plan first, then implementation. Editor can spawn sub-teams for exploration or review if needed."
}
```

**During execution:** The Editor agent, mid-refactor, encounters an unfamiliar utility module and decides it needs context:

```
Editor calls: spawn_team(
    task="Analyze the payment gateway adapters in src/payments/gateways/ — what interface do they share?",
    agent_names=["explorer"],
    mode="route"
)
```

The explorer sub-team runs, returns its findings. The Editor continues with full context. Later, after completing the refactor:

```
Editor calls: spawn_team(
    task="Review the strategy pattern refactor for correctness and check tests still pass",
    agent_names=["reviewer"],
    mode="route"
)
```

Result: A multi-level execution where the Editor autonomously sought help when it needed it — no manual sub-agent spawning by the user.

### Example 6: Custom agent in the mix

User has added `database.md` to `.igni/agents/` with `tags: [database, sql, migration]`.

**User:** "Create a migration to add a `last_login` column to the users table"

**Orchestrator decides:**
```json
{
  "team_mode": "coordinate",
  "agent_names": ["database", "editor"],
  "reasoning": "Database schema task. The custom 'database' agent has database expertise and tools. Editor handles file creation. Coordinate mode for sequential execution."
}
```

Result: Custom database agent designs the migration, Editor writes the file.

---

## Creating Custom Agents

Drop a `.md` file in any agents directory. That's it — it joins the pool immediately.

### Minimal Example (Claude Code compatible)

```markdown
---
name: docker
description: Manages Docker containers, images, and docker-compose configurations
tools: Bash
color: blue
---

You manage Docker environments. You can build images, run containers, manage compose stacks, and debug container issues.

Always check running containers before making changes.
Prefer docker-compose over raw docker commands when a compose file exists.
```

This file works in both Claude Code and igni. In igni, the Orchestrator uses the description to decide when to include this agent.

### With igni extensions (MCP + orchestration)

```markdown
---
name: database
description: Database operations including queries, migrations, schema design, and optimization. Connects to the project database via MCP.
tools: Bash, Write
color: green

# igni extensions
reasoning: true
reasoning_max_steps: 5
tags: [database, sql, migration, schema]
mcp_servers: [postgres]
---

You are a database specialist. You handle schema design, migrations, query optimization, and data operations.

## Rules
- Always read existing migrations before creating new ones
- Use the project's migration framework (check for alembic, knex, prisma, etc.)
- Never run destructive queries (DROP, TRUNCATE, DELETE without WHERE) without explicit user confirmation
- For schema changes, always create a migration file — never modify the database directly
- Explain query plans when optimizing

## Migration Naming
Use the format: `YYYYMMDD_HHMMSS_description.sql` (or framework equivalent)
```

### Example: Specialist Agent

```markdown
---
name: security-auditor
description: Security-focused code review that checks for OWASP Top 10 vulnerabilities, dependency issues, and security anti-patterns with confidence-based scoring
tools: Bash, WebSearch
color: red

# igni extensions
reasoning: true
tags: [security, review, audit, read-only]
---

You are a security auditor. You review code for vulnerabilities and security anti-patterns.

## What to Check
- SQL injection (parameterized queries?)
- XSS (output encoding?)
- CSRF (token validation?)
- Authentication flaws (session management, password hashing)
- Authorization gaps (access control on every endpoint?)
- Secrets in code (API keys, passwords, tokens)
- Dependency vulnerabilities (outdated packages)
- Insecure deserialization
- Path traversal

## Output Format
For each finding:
- **Severity**: Critical / High / Medium / Low
- **Location**: file:line
- **Issue**: What's wrong
- **Fix**: How to fix it
```

---

## Agent Loader

The agent loader is responsible for:

1. **Discovering** `.md` files across all agent directories
2. **Parsing** YAML frontmatter + markdown body
3. **Validating** required fields and tool references
4. **Resolving** tool identifiers to Agno toolkit instances
5. **Building** `agno.Agent` objects
6. **Registering** them in the agent pool

```python
# Simplified loader logic
class AgentPool:
    def __init__(self):
        self.agents: dict[str, Agent] = {}

    def load_directory(self, path: Path, priority: int):
        for md_file in path.glob("*.md"):
            definition = parse_agent_md(md_file)
            name = definition.frontmatter["name"]

            if name not in self.agents:
                self.agents[name] = AgentEntry(defn, scope, build_agent(defn))
            elif scope_beats(scope, self.agents[name].scope):
                # Same name: project beats global beats built-in
                self.agents[name] = AgentEntry(defn, scope, build_agent(defn))

    def describe(self) -> str:
        """Generate a summary of all agents for the Orchestrator."""
        lines = []
        for agent in self.agents.values():
            lines.append(
                f"- **{agent.name}**: {agent.description} "
                f"[tools: {agent.tools}] [tags: {agent.tags}]"
            )
        return "\n".join(lines)

    def get(self, name: str) -> Agent:
        return self.agents[name]
```

### Hot Reloading

When running in interactive mode, the agent pool watches the agent directories for changes. Adding, modifying, or removing a `.md` file updates the pool without restarting igni.

---

## Skills

Skills are reusable prompted workflows — task recipes invoked via `/skill-name`. While agents define **who** does the work, skills define **what** to do. See [Skills](SKILLS.md) for the full specification, format, and examples.

```
/deploy staging              — invoke the deploy skill
/explain src/auth/           — deep-dive explanation using CodeIndex
```

Skills use the same `SKILL.md` format as Claude Code — drop Claude Code skills into `.igni/skills/` and they work immediately.

---

## Comparison with Claude Code

| Aspect | Claude Code | igni |
|---|---|---|
| Agent file format | YAML frontmatter `.md` | **Same format** — files are cross-compatible |
| Skill file format | `SKILL.md` in named directory | **Same format** — Claude Code skills work as-is |
| Tool names | `Read`, `Write`, `Glob`, `Grep`, `Bash` | Same names accepted, mapped to Agno toolkits |
| Team composition | Static (manually spawn sub-agents) | Dynamic (Orchestrator assembles per-task) |
| Team interaction | Single agent loop, one-level sub-agents | Agno team modes (route, coordinate, broadcast, tasks) |
| Nesting depth | 1 level (sub-agents can't spawn sub-agents) | **Several levels** — an agent marked `can_orchestrate` spawns further, up to `orchestration.max_nesting_depth` (default 5) |
| Adding agents | Drop `.md` in `.claude/agents/` | Drop `.md` in `.igni/agents/` |
| Adding skills | Drop `SKILL.md` in `.claude/skills/name/` | Drop `SKILL.md` in `.igni/skills/name/` |
| Agent selection | User or parent agent decides | Orchestrator decides automatically |
| Skill execution | Runs inline or forked subagent | Runs inline or Orchestrator assembles a team |
| Migration path | — | Drop Claude Code agents + skills into igni, they just work |
