# Configuration

igni is configured through a layered system of config files, environment variables, and CLI flags.

## Configuration Hierarchy

(Highest priority first)

1. **CLI flags** — `--model`, `--no-web`, etc.
2. **Project local config** — `.igni/config.local.yaml` (gitignored, personal overrides)
3. **Project config** — `.igni/config.yaml` (committed to repo, shared with team)
4. **User config** — `~/.igni/config.yaml` (global, generated on first run)
5. **Defaults** — built-in sensible defaults

A project's config counts only once you trust the folder, and some keys it may never set — see [Workspace trust](#workspace-trust).

Each level deep-merges over the previous. On first run igni writes `~/.igni/config.yaml` as comments only — a header and commented-out examples, no active key — so it holds only what you add; the defaults live in the code and are the values this page lists.

### What in `.igni/` goes into git

`.igni/` holds both what a team shares and what is one person's. In a trusted
folder igni keeps a marked block in `.igni/.gitignore` (rewritten on every
start; lines outside it are left alone) that ignores only the personal and
runtime files:

| Ignored | Why |
|---|---|
| `*.local`, `*.local.*` — `agents.local/`, `skills.local/`, `settings.local.json`, `config.local.yaml` | one person's overrides |
| `agents.tmp/` | ephemeral agents; `/agents promote` keeps one ([AGENTS.md](AGENTS.md#the-lifecycle-create-promote-discard)) |
| `*.db` (and `-wal`/`-shm`/`-journal`) | sessions, memory, state |
| `credentials.json`, `workspace-trust.json`, `mcp-approved.json`, `mcp-tool-state.json` | credentials and this machine's decisions |
| `*.log`, `logs/`, `process_logs/`, `attachments/`, `worktrees/`, `projects/` | what a run leaves behind |
| `.initialized`, `.checksums.json`, `.update-check`, `*.new` | igni's bookkeeping, and an update it could not apply over your edit |
| `group-policy/` | the organisation's policy, pulled from the server |

Everything else is meant to be committed: `agents/`, `skills/`, `hooks/`,
`workflows/`, `output-styles/`, `tools/`, `evals/`, `config.yaml`,
`settings.json`, `rules.md`, `.mcp.json`, `plugins.json`, and the
`.gitignore` itself. Most runtime files live under `~/.igni`, not the
project's `.igni`; they are listed anyway, for a home directory kept in git.

## Models & Authentication

igni needs an LLM to run. Models are resolved through a **config-driven registry** — agent `.md` files reference models by name (e.g., `model: igni-1.0-27b`), and the registry maps that name to a provider, endpoint URL, model ID, and API key.

### Model Registry

The registry has two layers:

1. **Models your server advertises** — fetched from `/v1/chat/models` on
   the igni server you are signed in to, and merged into the registry at
   session start. Yours, not a vendor's: the URL comes from `api_url`,
   which has no default.
2. **Custom models (BYOM)** — entries you write, which always win. A
   same-named entry from the server is a no-op, so pinning a different
   timeout or provider survives every startup merge.

**There is no built-in registry.** This section said "Built-in registry
(hardcoded in defaults.py, shown here for reference)" and showed a
MiniMax entry pointing at a vendor host. There is no `defaults.py`,
`Settings().models.registry` is empty, and nothing ships a model
pointing anywhere — which is what being self-hosted means here. An
install that has never signed in has whatever you wrote and nothing
else.

A fetched entry looks like this once merged:

```yaml
# .igni/config.yaml
models:
  registry:
    igni-1.0-27b:             # igni's own model, served by your organisation
      provider: openai_like
      model_id: igni-1.0-27b
      url: https://api.your-igni-server.example/v1
      api_key: cloud_token    # use the credentials from `igni login`
      context_window: 131072  # what your GPU node serves (vLLM --max-model-len)
      vision: false
```

Agent `.md` files just reference the registry name:

```yaml
model: igni-1.0-27b          # → looks up "igni-1.0-27b" in the registry
```

### Resolution Order

When an agent references `model: <name>`:

```
1. Is <name> in models.registry?                    → use it (your entries, and
                                                       the ones your igni server
                                                       advertises, merged at start)
2. Does <name> contain ":" (e.g., "openai:gpt-4o")? → parse as provider:model_id
3. None of the above?                               → error: unknown model
```

A `provider:model_id` name has no registry row to name its key, so it reads
the provider's own variables: `ANTHROPIC_API_KEY` and `ANTHROPIC_BASE_URL` for
`anthropic`, `OPENAI_API_KEY` and `OPENAI_BASE_URL` for `openai_like`,
`GOOGLE_API_KEY` for `gemini`. For anything else, add a full registry entry
(`provider`, `model_id` and how to find the key).

### Option 1: Your organisation's igni server

igni server is self-hosted: your organisation runs it, and it holds the model
keys. Point igni at it once in `~/.igni/config.yaml` and sign in; the models
the server serves join the registry with no key on your machine. There is no
vendor-hosted server and no default one: until `api_url` is set, igni contacts
none.

```yaml
# ~/.igni/config.yaml
api_url: https://igni-api.acme.example
```

```bash
igni login                  # opens the portal's sign-in page; /login in the desktop app
```

**Device-flow login:** `igni login` (or `/login` in the desktop app) opens your browser to your igni server's portal. After you authenticate, the CLI automatically receives your access token and model credentials. Platform credentials are saved to `~/.igni/credentials.json` (token, email, expiry). Model credentials (API key, URL) are saved to `~/.igni/config.yaml`.

No manual model configuration needed — the models your server advertises are merged into the registry (below).

#### Cloud model auto-discovery

When you're logged in, igni fetches the deduplicated `(model, base_url)` catalogue from your your igni server key pool (`GET /v1/chat/models`) and merges each entry into the local registry on session start. Opening the model picker (`/model`) refreshes the catalogue so models added on the portal show up without restarting the CLI.

Cloud-discovered entries always use `api_key: cloud_token` (your login credentials) and are tagged with `source: "cloud"`. Each is reached on the API the server names for it: a model whose catalogue row says `"api": "anthropic"` becomes a `provider: anthropic` entry at `api_url` (igni server's `POST /v1/messages`); any other is a `provider: openai_like` entry at `{api_url}/v1` (its `/v1/chat/completions`). **User-defined entries always win** — if your config already defines `gpt-4o`, the cloud entry with the same name is skipped, so pinned timeouts and provider overrides survive.

Failure modes are all soft: missing token, network error, timeout (3 s), and non-200 responses each degrade silently to whatever's already in the local registry. Signed in to a named server, a failed fetch or a server that lists no models is logged as a warning with the reason.

A sign-in takes effect at once: signing in, signing in again, or choosing another server reads the catalogue and rebuilds every open session, so the server's models are there without a restart.

**Which model is the default.** `--model`, `/model` and `models.default` win. The picker writes your choice to `models.default` in `~/.igni/config.yaml`; in the cloud, where no config file is read, it is kept in the workspace's database instead and used while the server still serves it, so a restart keeps it. With no choice at all, igni takes the default model of your group's main agent, when the group pack carries one ([below](#the-groups-main-agent)), else the first model the server lists.

### Option 2: Bring Your Own Model (BYOM)

Add entries to `models.registry` in your config. These override built-in entries with the same name, or add entirely new models.

```yaml
# .igni/config.yaml
models:
  registry:
    # your igni server model — uses login credentials
    igni-1.0-27b:
      provider: openai_like
      model_id: igni-1.0-27b
      url: https://igni-api.acme.example/v1
      api_key: cloud_token
      context_window: 131072
      vision: false

    # igni 1.0 27B on your own GPU node (vLLM), inside your network
    igni-1.0-27b-local:
      provider: openai_like
      model_id: igni-1.0-27b
      url: http://vllm.acme.internal:8000/v1
      context_window: 131072
      vision: false

    # Direct API key — vision-capable model
    GPT-5.4:
      provider: openai_like
      model_id: gpt-5.4
      api_key: sk-proj-...your_key_here
      context_window: 1048576
      vision: true

    # Environment variable for API key
    gpt-4o:
      provider: openai_like
      model_id: gpt-4o
      api_key_env: OPENAI_API_KEY
      vision: true

    # Claude, native Messages API, key from a shell command (e.g., 1Password, vault)
    claude:
      provider: anthropic
      model_id: claude-opus-5-5
      api_key_cmd: "op read op://Dev/anthropic/api-key"
      context_window: 1000000
      vision: true

    # Claude through an Anthropic-compatible gateway inside your network
    claude-internal:
      provider: anthropic
      model_id: claude-opus-5-5
      url: https://llm-gateway.bank.internal/anthropic
      api_key_env: LLM_GATEWAY_KEY
      context_window: 1000000
      thinking: {type: adaptive, display: summarized}
      effort: high
      max_tokens: 32000
```

Now agents can reference `model: gpt-4o` or `model: claude` in their `.md` files.

There are three providers:

- **`openai_like`** — any OpenAI-compatible chat-completions API: MiniMax, OpenAI, Groq, Together AI, OpenRouter, Ollama, vLLM, llama.cpp.
- **`anthropic`** — Claude over Anthropic's native Messages API, or any Anthropic-compatible API ("Anthropic-like": a gateway or proxy that serves `POST /v1/messages`). Native means prompt caching, extended thinking, and images and PDFs sent as Claude's own content blocks, none of which survive Anthropic's OpenAI-compatibility layer. Use it for Claude rather than `openai_like` with Anthropic's `/v1` URL.
- **`gemini`** — Google's Gemini API through `google-genai`.

#### The `anthropic` provider

- **`url`** is optional. Without it requests go to `https://api.anthropic.com`; with it they go to your gateway instead. Give the base URL — the SDK adds `/v1/messages` itself, and a trailing `/v1` is dropped if you write one.
- **Keys** resolve exactly as for `openai_like` (`api_key`, `api_key_env`, `api_key_cmd`, `cloud_token`), and the key is sent as `x-api-key`. With `cloud_token`, igni server's current token also goes as `Authorization: Bearer`, read at each request.
- **Nothing is taken from the machine's environment.** The Anthropic SDK would otherwise read `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_BASE_URL` and an `ant` CLI profile; igni passes the endpoint and the key explicitly, so the registry entry is the whole story. To use `ANTHROPIC_API_KEY`, say so: `api_key_env: ANTHROPIC_API_KEY`.
- **Prompt caching** is on by default. The tool list, the system prompt and the conversation carry `cache_control`: the conversation on its last block, where each request writes it, and on the block the request before ended on, where it reads it back. Each step of a turn, a tool call and its result, reads everything before it from the cache and writes only what it added — in a replayed coding session about 88% of the prompt is read from the cache, against 47% with only the system prompt and tools marked. Breakpoints the request already carries are left alone, and there are never more than Anthropic's four. `prompt_caching: false` turns it all off.
- **`prompt_cache_ttl`** is how long a cached prompt lives: `5m` (the default) or `1h`. An hour costs twice as much to write as five minutes and pays only when replies come more than five minutes apart; every breakpoint takes the same TTL. A cloud model takes the one igni server names for it.
- **Thinking** is off unless the model does it by default. `thinking` is passed to the API unchanged — `{type: adaptive}` on current models (Opus 4.6 and later), `{type: enabled, budget_tokens: N}` only on older ones that still take it. `effort` (`low`, `medium`, `high`, `xhigh`, `max`) sets `output_config.effort`.
- **`temperature` is not sent.** The API version igni's SDK speaks (`2026-10-21`) has no sampling parameters and answers `temperature`, `top_p` or `top_k` with a 400 at any value, so a row that sets `temperature` logs a warning and goes without it.
- **`max_tokens`**, when unset, is igni server's `max_output_tokens` for a cloud model; with none from either, the Messages API (which requires one) gets 8192 (`ANTHROPIC_FALLBACK_MAX_TOKENS`), and igni logs once that the connection, or the entry, should set the real one.
- **`context_window`**: set it. Without it igni assumes 128k.

### Registry Entry Fields

| Field | Type | Required | Description |
|---|---|---|---|
| `provider` | string | yes | `openai_like` for any OpenAI-compatible API, `anthropic` for Claude or an Anthropic-compatible API, `gemini` for Gemini |
| `model_id` | string | yes | Model identifier sent to the API (e.g., `igni-1.0-27b`, `gpt-4o`, `claude-opus-5-5`) |
| `url` | string | yes* | API base URL (e.g., `https://api.openai.com/v1`). Omit only for OpenAI models that use the default endpoint. *Optional for `anthropic`, which defaults to `https://api.anthropic.com` |
| `api_key` | string | no | API key value, or `cloud_token` to use your igni server login credentials |
| `api_key_env` | string | no | Environment variable name containing the API key |
| `api_key_cmd` | string | no | Shell command that outputs the API key (e.g., `op read ...` for 1Password) |
| `context_window` | int | no | Context window size in tokens. Falls back to 128k if not set |
| `vision` | bool | no | Whether the model supports image input. Default `false`. When `true`, file references (images, PDFs) are attached as multimodal content, and the model is told the attached images, audio and video are already visible to it; one that could not be attached is described by its metadata and the model is told it was not attached. When `false`, file paths are resolved so the AI can read them via tools; images, audio and video are described by their metadata only (name, path, type, size, pixel size) and the model is told not to read their content |
| `temperature` | float | no | Default temperature for this model. Not sent for `anthropic` |
| `max_tokens` | int | no | Max output tokens. Unset: a cloud model takes igni server's `max_output_tokens` (an admin's, the connection's, or what the provider's model listing reported); with none, an OpenAI-compatible or Gemini request sends no limit and the provider's own maximum applies, and an `anthropic` entry sends 8192, the Messages API requiring one. No model name decides a limit |
| `timeout` | int | no | Request timeout in seconds. Default 60 |
| `thinking` | object | no | `anthropic` only. The Messages API `thinking` object, sent as written (e.g. `{type: adaptive}`) |
| `effort` | string | no | `anthropic` only. `output_config.effort`: `low`, `medium`, `high`, `xhigh` or `max` |
| `prompt_caching` | bool | no | `anthropic` only. `cache_control` on the tools, the system prompt and the conversation. Default `true` |
| `prompt_cache_ttl` | string | no | `anthropic` only. `5m` or `1h`: how long a cached prompt lives. Default `5m`; a cloud model takes igni server's |

**When a provider asks igni to wait.** A model call that fails with a
retryable error is tried again. When the provider says how long to wait —
a `Retry-After` or `retry-after-ms` header, or its message ("Please wait 60
seconds", "try again in 2s") — igni waits that long before the retry, up to
120 seconds, instead of Agno's fixed one second.

> **API key resolution order:** `api_key` (direct) → `api_key_env` (env var) → `api_key_cmd` (shell command). The special value `cloud_token` resolves to your igni server login credentials (from `/login`), and is sent only to your igni server: an entry whose requests go to any other origin than `api_url` (scheme, host and port) gets no token, whichever config file it came from.

### Cloud models through igni server

Claude on AWS Bedrock, Vertex AI or Microsoft Foundry, and the OpenAI-style
models on Azure OpenAI or Vertex AI, are reached **through igni server**,
not directly. The server signs for each cloud with its own identity (an
IAM role, a role it assumes, Workload Identity, a managed identity) or a
credential an admin stored in the portal. igni only sends its own igni
server token, so no laptop and no Fleet VM holds a cloud credential.
Requests signed with a cloud's own credentials (SigV4, Google OAuth) are
not something igni makes itself: a Bedrock or Vertex URL in a registry
entry does not work.

The server serves each model on its own API: Claude on Anthropic's
(`/v1/messages`), everything else on the OpenAI-compatible one
(`/v1/chat/completions`). Use the provider that matches:

```yaml
models:
  registry:
    # Claude — on whichever of Anthropic, Bedrock, Vertex or Foundry the server routes it to
    claude:
      provider: anthropic
      model_id: claude-opus-5-5          # the name the server's backend serves
      url: https://igni.example.com      # your igni server, the same origin as api_url
      api_key: cloud_token
      context_window: 1000000

    # Gemini on Vertex AI, or a model on Azure OpenAI
    gemini:
      provider: openai_like
      model_id: gemini-pro
      url: https://igni.example.com/v1
      api_key: cloud_token
```

`cloud_token` is sent only to your igni server's origin, so `url` must be
on it. Which models a server serves, and on which API, is listed by
`GET /v1/chat/models` (each entry's `api` is `openai` or `anthropic`).

### Comparison with Claude Code

Claude Code uses a simple alias map (`"sonnet"` → `"claude-sonnet-4-6"`) because it only supports Anthropic models. igni needs a full registry because it's multi-provider — each model name must resolve to a provider class, endpoint URL, model ID, and credentials.

| Aspect | Claude Code | igni |
|---|---|---|
| Model resolution | Alias map (string → string) | Config-driven registry (name → provider + URL + key) |
| First-party API | `ANTHROPIC_API_KEY` | `/login` device-flow to your organisation's igni server; the models are the ones it serves |
| Hosted endpoint | `api.anthropic.com` | None: igni hosts no model; `api_url` points at your own igni server |
| AWS Bedrock | `CLAUDE_CODE_USE_BEDROCK` | Through igni server: `provider: anthropic`, `url` your igni server, `api_key: cloud_token` — the server signs for Bedrock |
| Google Vertex | `CLAUDE_CODE_USE_VERTEX` | Through igni server, the same way: `provider: anthropic` for Claude, `openai_like` for Gemini |
| Custom base URL | `ANTHROPIC_BASE_URL` | `url` field per registry entry |
| Adding new models | Not supported (Anthropic only) | Add a registry entry in config |
| Key helper script | `apiKeyHelper` | `api_key_env` or `api_key_cmd` per model |

The key difference: Claude Code only supports Anthropic models through different providers. igni supports **any model from any provider** — MiniMax, OpenAI, Anthropic (natively, through `provider: anthropic`), Groq, local Ollama, etc. The config-driven registry means adding a new provider is a config change, not a code change.

---

## Config File Format

```yaml
# .igni/config.yaml

# Model configuration
#
# Model resolution order:
#   1. The models in models.registry: your own entries (BYOM — any
#      OpenAI-compatible, Anthropic or Gemini endpoint), merged with
#      the ones your igni server serves once you `igni login`
#   2. "provider:model_id" written in place
#
# There is no built-in or vendor-hosted model: configure one here, or
# sign in to your organisation's igni server (api_url above).

models:
  default: "igni-1.0-27b"             # Default model for most agents (served by your igni server)
  max_context_window: 200000          # Hard ceiling for context usage (see below)

  # Model registry: maps model names (used in agent .md files) to providers.
  # The hosted catalogue's entries — every model your igni server offers —
  # route through your igni server and are merged in at session start.
  # Add entries here to register new models or to override a hosted one.
  #
  # There is one default, not a default and a fast one: `fast:` used to
  # sit here and did nothing, because the models block has no such field
  # and an unknown key is dropped without a word. To use a different
  # model, name it — `models.default` below, a `model:` in an agent's
  # frontmatter, `igni --model <id>`, or `/model` in a session.
  registry:
    # Example: Gemini (direct API key)
    # gemini-3.8-flash:
    #   provider: openai_like
    #   model_id: gemini-3.8-flash
    #   url: https://generativelanguage.googleapis.com/v1beta/openai/
    #   api_key: AIzaSy...

    # Example: OpenAI (env var)
    # gpt-4o:
    #   provider: openai_like
    #   model_id: gpt-4o
    #   url: https://api.openai.com/v1
    #   api_key_env: OPENAI_API_KEY

    # Example: Claude, native Messages API (shell command)
    # claude:
    #   provider: anthropic
    #   model_id: claude-opus-5-5
    #   api_key_cmd: "op read op://Dev/anthropic/api-key"

    # Example: Claude through an Anthropic-compatible gateway
    # claude-internal:
    #   provider: anthropic
    #   model_id: claude-opus-5-5
    #   url: https://llm-gateway.bank.internal/anthropic
    #   api_key_env: LLM_GATEWAY_KEY

    # Example: local Ollama model (no key needed)
    # local-llama:
    #   provider: openai_like
    #   model_id: llama3.3:70b
    #   url: http://localhost:11434/v1

    # Example: OpenRouter
    # openrouter-minimax:
    #   provider: openai_like
    #   model_id: minimax/minimax-m2.7
    #   url: https://openrouter.ai/api/v1
    #   api_key_env: OPENROUTER_API_KEY

# Permission levels
permissions:
  # "ask" = confirm before use, "allow" = auto-allow, "deny" = block
  file_write: "ask"
  file_read: "allow"             # no effect: igni has no read tool (SECURITY.md)
  shell_execute: "ask"
  shell_restricted: "allow"       # no effect: reads ask in default mode (SECURITY.md)
  web_search: "ask"               # a request out of the network: asked each time
  web_fetch: "ask"
  git_push: "ask"
  git_destructive: "ask"          # force-push, reset --hard, etc.

# Safety
safety:
  protected_paths:                 # Paths that cannot be written to
    - ".env"
    - ".env.*"
    - "*.pem"
    - "*.key"
    - "credentials.*"
    - "secrets.*"
  blocked_commands:                # Shell commands that are always blocked
    - "rm -rf /"
    - ":(){ :|:& };:"
  max_file_size_kb: 500            # Max file size for reads (KB)
  require_confirmation:            # Actions that always require confirmation
    - "git push"
    - "git push --force"
    - "npm publish"
    - "pip install"

# Memory & storage
storage:
  # Where igni keeps its state. Each project gets its own database
  # under <data_dir>/projects/<id>/state.db (sessions, scheduler, loop,
  # processes, and the user's memory through Agno), and the one global
  # database — which folder a session is in, window state, local
  # notifications — sits beside them.
  data_dir: "~/.igni"
  # Tool execution log
  audit_log: "~/.igni/audit.log"
  max_history_runs: 10000            # Effectively unlimited (auto-compact handles context)
  # Move the state out of the local files with a SQLAlchemy URL —
  # PostgreSQL in the cloud (docs/CLOUD.md §9). IGNI_DATABASE_URL wins
  # over this: it is a deployment's decision, made where the process is
  # started.
  # database_url: "postgresql://user:pass@host:5432/igni"

# Context compression
#
# igni uses a two-layer compression strategy to keep conversations
# within a token budget:
#
# 1. **Tool result compression** (Agno CompressionManager)
#    Automatically compresses tool outputs (file contents, shell output, etc.)
#    when context usage reaches 80% of the effective context window.
#
# 2. **Conversation history compaction** (igni's compact_if_needed)
#    At the same 80% threshold, igni generates a session summary covering
#    the whole conversation, then clears the verbatim history: every turn
#    is replaced by the summary, which every later prompt carries (as
#    /compact does). When no summary can be produced, nothing is cleared.
#
# The effective context window is:
#
#     effective = min(model_context_window, max_context_window)
#
# So if a model reports a 1M-token window, compression still triggers at
# 80% of 200k (160k tokens) by default. If a model has a *smaller* window
# (e.g. 32k), that smaller value is used — the ceiling never inflates the
# actual model limit.
#
# Tune this based on your cost/quality trade-off:
# - Lower values (e.g. 100000) → more aggressive compression, lower cost
# - Higher values (e.g. 500000) → more context retained, higher cost
# - Set to a very large number to effectively disable the ceiling
#
# The setting is models.max_context_window (shown above in the models section).

# Project rules
# Controls cross-tool compatibility for project instruction files.
# When cross_tool_support is true, igni reads CLAUDE.md files
# in addition to igni.md at every level (root + subdirectories).
rules:
  cross_tool_support: true         # also reads CLAUDE.md files (set false to disable)

# Project context
context:
  project_file: "igni.md"         # Project instructions file
  ignore_patterns:                 # Patterns to exclude from search
    - "node_modules/"
    - ".git/"
    - "__pycache__/"
    - "*.pyc"
    - ".venv/"
    - "dist/"
    - "build/"

# Orchestration
orchestration:
  max_nesting_depth: 5             # Max recursive sub-team depth
  max_total_agents: 20             # Max agents per request
  sub_team_timeout: 1800           # Seconds before sub-team times out
  max_task_iterations: 10          # Max iterations for tasks-mode teams

# What one turn may spend
#
# A turn that reaches one of these ends: the model is told, and may
# answer once more in that same turn. The main agent's tool calls and
# every sub-agent's count against the same budget.
#
# max_turn_seconds, when unset (the default), is models.max_run_timeout
# (300 by default), so a config written before this block still bounds
# its turns; when set, it wins over that timeout. The clock stops while
# an approval waits on a person, the main agent's or a sub-agent's, and
# that wait does not count against the turn.
limits:
  max_tool_calls: 40               # Tool calls one turn may make
  # max_turn_seconds: 300          # Wall clock for one turn (seconds); unset = models.max_run_timeout
  max_turn_tokens: 0               # Token ceiling for one turn; 0 means none
  detect_loops: true               # End a turn that repeats the same call

# Task scheduling (background jobs)
scheduler:
  poll_interval: 30                # Seconds between checking for due tasks
  task_timeout: 300                # Max seconds per scheduled task (5 min)
  max_concurrent: 1                # Max tasks running at once (bounded by semaphore)
  approval_wait_hours: 24          # How long a run paused on an approval waits before it gives up
  keep_runs: 30                    # A task keeps the sessions of its last N runs; older ones are deleted

# Agents & Skills
# By default, igni scans its own directories AND Claude Code's. Codex
# agent definitions (AGENTS.md, .codex/, ~/.codex/) are not read.
# Set cross_tool_support: false to only scan igni directories.
agents:
  cross_tool_support: true         # also scans .claude/agents/ and ~/.claude/agents/
  # igni dirs (always scanned):
  #   .igni/agents/              (project, committed)
  #   .igni/agents.local/        (project, gitignored)
  #   ~/.igni/agents/            (user global)
  # Cross-tool dirs (when cross_tool_support: true):
  #   .claude/agents/             (Claude Code project)
  #   ~/.claude/agents/           (Claude Code user global)

skills:
  cross_tool_support: true         # also scans .claude/skills/
  auto_trigger: true               # Allow Orchestrator to auto-trigger skills
  # igni dirs (always scanned):
  #   .igni/skills/              (project, committed)
  #   .igni/skills.local/        (project, gitignored)
  #   ~/.igni/skills/            (user global)
  # Cross-tool dirs (when cross_tool_support: true):
  #   .claude/skills/             (Claude Code project)
  #   ~/.claude/skills/           (Claude Code user global)

# Embeddings are not configurable, and not igni's. igni has no embedder:
# the CodeIndex extension embeds its local index with all-MiniLM-L6-v2
# (384 dimensions), fixed, because its vector index is fixed to match.
#
# This section previously documented an `embeddings:` block with a
# `default` and a BYOM `registry`, mirroring `models.registry`. No such
# setting exists, and `Settings` drops unknown keys in silence — so a
# config file written from that documentation did nothing at all, with
# no error to say so.

# Learning
learning:
  enabled: true                    # Enable learning across sessions
  user_profile: false              # Build user preference profiles
  user_memory: true                # Persist user-specific memories
  session_context: false           # Carry session context forward
  entity_memory: false             # Track entities across conversations
  learned_knowledge: false         # Not usable yet: igni wires no knowledge base, so every save fails

# Reasoning tools
reasoning:
  enabled: false                   # Add think/analyze tools to agents
  add_instructions: true           # Include reasoning instructions in prompt
  add_few_shot: false              # Include few-shot examples

# Guardrails
guardrails:
  pii_detection: true              # Refuse a message carrying PII, before any model call
  prompt_injection: false          # Detect injection attempts (pre-hook)
  moderation: false                # OpenAI moderation API (pre-hook)

# Agent evaluations
evals:
  judge_model: "igni-1.0-27b"       # Model for AccuracyEval LLM-as-judge
  num_iterations: 3                  # Default AccuracyEval iterations per case
  accuracy_threshold: 7.0            # Default passing score (0-10 scale)
  timeout_per_case: 600              # Seconds per eval case; 0 disables

# Display
display:
  markdown: true                   # Render replies as Markdown
  show_tool_calls: true            # Show which tools agents are using
  show_routing: false              # Show Router agent decisions
  show_reasoning: false            # Show reasoning chain steps
  color_theme: "auto"              # auto, dark, light
```

These are display preferences the host hands to the windows and to
extensions (an extension reads them through the host's display object).
The headless `igni -m` / `igni -p` does not apply them: it prints the reply
alone, rendered as Markdown on a terminal and as written to a pipe, with no
tool-call, routing or reasoning lines; `--no-color` turns its colour off.

### PII refusals

`guardrails.pii_detection` (on by default) checks every message before it is
sent to a model: a chat in igni's window or the desktop app, a cloud VM's
igni, `igni -m`, a scheduled task. It runs inside igni (an Agno pre-hook on
the main agent), on the machine or VM that runs igni, so a refused message
never leaves it: no model call is made, and the model never sees the message
or the refusal. It looks for email addresses, phone numbers, US social
security numbers and credit card numbers, by pattern.

Names set aside for documentation and tests pass: addresses at `example`,
`example.com`, `example.net`, `example.org`, `.test`, `.invalid`,
`.localhost` and their subdomains (RFC 2606, RFC 6761), and the fictional
555-0100 to 555-0199 phone numbers. A seed script's `admin@acme.example` is
sent; `admin@acme.com` is refused.

A refusal names each kind it found and where, never the value:

```
Potential PII detected in input: an email address on line 4, columns 9–30. The message was not sent to the model. ...
```

Something found in text igni added to the message (an attached or mentioned
file, a hook's context) is named without a place. On the wire the run ends
with `run_error` carrying `code: "pii_detected"` and `findings`, one
`{kind, where, start, end, line, column}` per finding (`start`/`end` count
characters from 0 in the person's text, `end` exclusive; `line`/`column` from
1; all null when `where` is `context`). The other guardrails refuse with
`code` `prompt_injection` or `input_not_allowed` (moderation); every other
failure, a provider's among them, has an empty `code`.

**How an organisation sets it.** `guardrails` is an ordinary setting: an
admin adds a `settings` entry (JSON) to the group's policy on igni server,
and it applies to every member's igni, a cloud VM's included, above the
person's own configuration (see below):

```json
{"guardrails": {"pii_detection": false}}
```

The managed-settings file sets it for one machine the same way. A person can
change it in their own `config.yaml` only where neither sets it.

## Organisation group policy

An organisation's admins publish settings, agents, hooks, MCP servers and
workflows for each group on igni server. igni fetches the signed-in person's
pack at start, at sign-in, every `group_policy.poll_seconds`, and at once when
igni server's notification stream sends a `policy` event (the person moved to
another group or out of one, their group deleted, or its mode changed). A
pack that failed to load is loaded again at every later poll or new chat
until it succeeds. igni caches it under
`<storage.data_dir>/group-policy/`, and applies its `settings` above CLI flags
and below the managed-settings file.

**What a pack that arrives later changes.** In sessions that are already open,
the blocks that decide what an agent may do and what a turn may spend hold at
once: `permissions`, `safety`, `limits`, `guardrails`, `orchestration` and
`network`. They are merged again as at a start, so a rule the pack no longer
has is gone. The group's agents, skills and hooks follow with the next turn.
Everything else the pack sets, its MCP servers, rules, output styles and
plugins included, is read at the next start. A pack that is gone or no longer
verifies leaves the rules read last in place until igni server signs another,
or signs that there is none.

**Your own stricter rules stay.** The group's `permissions.deny` and
`permissions.ask` are added to yours, never put in their place. What you denied
on the command line, and what you answered in an approval dialog, stays too.

In a cloud VM that has never had its pack, a step waits for it, up to
`group_policy.first_pack_wait_seconds` (default `120`; `0` does not wait),
so its first calls are decided in the group's mode and not in Ask.

### How a pack is verified

igni server signs each pack as a compact JWS, using the key it signs igni
tokens with and publishes at `<api_url>/.well-known/jwks.json` (`RS256`, `kid`
in the header, `typ: igni-group-policy+jwt`). The payload carries the pack
(`policy`), `iss` (the server's public URL), `sub` (the person it was served
to), `org`, `iat` and a monotonic `version`. It has no expiry, so a cached pack
keeps working offline.

igni stores the JWS exactly as received (`pack.jws`) and verifies it both when
it is fetched and every time it is read at start-up, before any of it is
merged:

- the signature, against a trusted key (below);
- `iss` against the configured `api_url`;
- `sub` against the person signed in (`~/.igni/credentials.json`);
- `version`: not older than the newest pack this install has accepted (a
  rollback is refused);
- `org`: when the signed-in session names an organisation, the pack's must be
  the same one.

A pack that is missing, unsigned, edited, signed by another key, issued by
another server, person or organisation, or older than one already applied is
**never merged**.

A group's hooks run on your machine outside the agent's permissions. Whether
they run is yours to decide with `hooks.group` (`run`, `ask` or `refuse`) in
your own `~/.igni/config.yaml` or with `--strict` (at least `ask`); the pack
cannot set it. See [Hooks](HOOKS.md#your-organisations-hooks-hooksgroup).

The pack's agents, hooks, MCP servers, scripts, workflows and plugin entries
are files under `group-policy/` that their loaders read directly (workflows
from `group-policy/workflows/`, read at every look, so a pack that arrives
later is listed without a restart). At every start, once
the pack has verified, igni rebuilds them from it: a deleted or edited org
agent or hook is written back, and a file or plugin directory added beside
them is removed. With no pack this install may apply, they are removed. A
plugin installed from a git `source_url` is not re-cloned at start-up; the
next fetch does that. If the rebuild fails, the settings still apply, unless
`group_policy.required` is on, in which case no session starts.

When a person has no pack (no organisation, or no group), igni server says
so in a signed answer (`no_pack: true`) rather than an empty response. igni
verifies it like a pack, then removes the cached pack and everything derived
from it. Because the answer carries a `version`, an older pack put back
afterwards is refused as a rollback. A verified "no pack" satisfies
`group_policy.required`. Only the signed content is applied; the plain fields in the
same response are ignored. The old unsigned `group_settings.json` is no longer
written or read, by igni or by the desktop app, which verifies the same JWS
itself before it reads `air_gapped`, `update_endpoint`, `update_check_ttl` or
`runtime_python` from a group's policy.

### Trusted keys, and what pinning buys

```yaml
# managed-settings.yaml only (or the environment, below)
group_policy:
  trusted_keys:          # RFC 7638 JWK thumbprints of igni server's signing keys
    - 3q2-7wABCDEF...    # igni server's `kid` for a key it generated is its thumbprint
  required: true         # no verified pack, no agent session
```

1. **Pinned keys**, `group_policy.trusted_keys`: thumbprints, computed by igni
   from the key itself (never read from the `kid`). The key material still comes
   from igni server's JWKS, but only a key with a pinned thumbprint is used.
2. **Otherwise**, igni server's JWKS, fetched over TLS when the pack is fetched
   (an unpinned JWKS over plain HTTP is trusted only from loopback), and cached
   beside the pack (`jwks.json`) for offline starts.

Without a pin, the cached JWKS lives in the same user-writable directory as the
pack. It stops a repository, a stray file or a forged pack on its own, but
**not the person who owns the machine** or malware running as them: whoever can
write the directory can replace the pack and the keys together. A pinned key
closes that: a forged pack needs a key whose thumbprint the administrator
pinned, which only igni server holds. Pin every key igni server publishes,
including a newly staged one before it activates (igni server stages a
rotated key before it signs with it), or packs signed after a rotation will not verify.

Deleting the pack is something no signature can prevent. That is what
`group_policy.required` is for.

### `group_policy.required`

- **On:** a missing or invalid pack is not ignored. If somebody is signed in,
  igni first tries to fetch a valid pack from igni server. If that fails, no
  agent session starts: `igni -m` exits with a message, and the desktop backend
  still comes up (so the person can sign in) but refuses every run, scheduled
  task and workflow agent step, saying to connect to igni server, sign in and
  restart igni.
- **Off (default):** an unusable pack is ignored with a warning and igni runs
  on local settings.

The desktop app's own four settings never fail closed: with no verified pack
it uses the managed-settings file and `~/.igni/config.yaml` alone. Put a
setting that must hold for the desktop shell in the managed-settings file.

### Where igni runs: the group's mode

An admin chooses, per group in the portal, where igni runs for its people,
and igni server signs it into the pack as `mode`:

| `mode` | On the person's computer |
|---|---|
| `local_and_cloud` (default; also a pack without `mode`) | igni runs here, and the desktop app offers a switch to the person's cloud igni where they have one |
| `local` | igni runs here only; igni server and the gateway refuse the person a cloud igni |
| `cloud` | no agent run here: the backend boots so the person can sign in, but refuses every run, scheduled task and workflow agent step, and `igni -m` exits, saying "Your organisation runs igni for you in the cloud." The desktop app chats with their cloud igni instead |

A mode this igni does not know is read as `local_and_cloud`, with a warning.
The mode is read from the verified pack, so it holds offline.

**`cloud` needs a desktop app that knows the mode:** the first igni-app
release after 1.0.5. An older desktop app ignores `mode` and keeps running
igni on the person's computer, so update your people's desktops before you
switch a group to `cloud`. `local` holds for every desktop, old or new:
igni server and the gateway refuse the person a cloud igni whatever the app
does.

### The group's main agent

A pack may carry one agent entry flagged `is_main`. It is not a specialist:
igni writes it to `group-policy/main-agent/igni.json` and, while the pack
holds it,

- its body replaces igni's built-in main prompt as the base that
  extensions' prompt edits land on, with `{{AGENT_CATALOG}}` and the other
  placeholders filled as before;
- its `model` is the default model when the person chose none (their
  remembered choice, `models.default`, `--model` or `/model` win); a pack
  change re-picks a default igni chose itself;
- its `agents` list is the only specialists the main agent sees and can
  start with `spawn_agent` / `spawn_team`.

A pack without one leaves igni's built-in main prompt, unchanged.

### Managed-only settings

`group_policy.trusted_keys` and `group_policy.required` are honoured **only**
from the managed-settings file and the environment:

- `IGNI_GROUP_POLICY_TRUSTED_KEYS` — comma- or space-separated thumbprints.
  Replaces the managed file's list when set.
- `IGNI_GROUP_POLICY_REQUIRED=1` (also `true`, `yes`, `on`) — turns
  `required` on; it never turns it off.

The same keys in `~/.igni/config.yaml`, a project's config, a CLI flag or the
group pack itself are ignored with a warning: whoever could set them could pin
a key of their own, or make a missing policy harmless.

`workspace_trust` and `telemetry` (below) are organisation-only too, but the
group pack may set them as well as the managed file and the environment.

## Workspace trust

Opening a folder never runs its code or loosens igni's safety until you trust
the folder. A repository is written by whoever can commit to it, so the things
it brings that run code — or that would switch safety off — wait for trust.

**What an untrusted folder does not get**

| Gated | Where it comes from |
|---|---|
| Custom tools (imported = run) | `.igni/tools/*.py` |
| Hooks | `.igni/settings*.json`, `.claude/settings*.json` |
| Workflows (discovery evaluates each file) | `.igni/workflows/*.mjs`, and the deprecated fallback `.claude/workflows/*.mjs` |
| Language servers | `.lsp.json` |
| Monitors | `.monitors.json` |
| Project plugins | `.igni/plugins/`, `.claude/plugins/` |
| Markdown commands' `` !`cmd` `` tokens | `.igni/commands/`, `.claude/commands/` (the token becomes a "not run" marker; the command itself still loads) |
| `permissions.*` (rules, categories, `mode`) and `safety.*` (safety lists, Bypass guard) | `.igni/config.yaml`, `config.local.yaml`, `settings.json`, `settings.local.json` |
| A model's `api_key_cmd` (a program igni runs for the key) and `api_key_env` (a variable of your environment, sent to the URL the same file names) | `models.registry.*` in `.igni/config.yaml`, `config.local.yaml` |
| The key your own config gives a model the project re-points (a different `url` or `provider`): the entry keeps only a key the project itself gives | `models.registry.*` in `.igni/config.yaml`, `config.local.yaml` |

Keys a project may never set, trusted or not, stay as before: `network`,
`air_gapped`, `api_url`, `portal_url`, `update_endpoint`,
`plugins.marketplaces`, `storage.data_dir` — and now `workspace_trust`.

Everything else works untrusted: reading files, `igni.md` and rules, markdown
agents, skills and commands, and the rest of the project's config. A
project's `.mcp.json` is still governed by its own first-use approval
([MCP](MCP.md)). Your own `~/.igni` tools, hooks and settings, and your
organisation's, are not the folder's and are unaffected.

A trusted folder behaves as before, except that **managed values are final**:
a permission field set in the managed-settings file or the group policy cannot
be loosened by any lower tier, a trusted project included. A managed
`shell_execute: ask` holds against a project's `allow: [Bash]` — the category
is enforced even though `ask` is its default, and a lower tier's looser rules
for its tools are dropped.

**Where the decision is kept.** `~/.igni/workspace-trust.json` — per user,
never in the repository. Each entry is keyed by the folder's canonical path
(symlinks resolved, and each part spelled as its directory lists it, so on a
case-insensitive disk `/users/me/proj` and `/Users/me/Proj` are one folder)
*and* its git remote, normalised (`git@github.com:acme/app.git`
→ `github.com/acme/app`, credentials removed). The remote is read from
`.git/config` directly; igni does not run `git` in a folder it does not trust.
So a moved or renamed clone asks again, and so does a different repository
checked out at a trusted path. A folder with no remote is keyed by its path.
Every change holds an exclusive lock on a lock file beside it, so backends
and terminals trusting folders at the same time each keep their answer.

**Being asked.** A decision is one of *Trust*, *Don't trust* or *This time
only* (trusted until the process exits). Until someone answers, the folder
runs untrusted.

- Desktop and web: the app asks when a folder nobody has decided about opens,
  showing the path and git remote. Answering *Trust* loads the folder's tools,
  hooks and settings without reopening it.
- `igni -m` on a terminal: asks the first time.
- Headless (`-p`, `-m` with no terminal, CI): never asks. The folder is
  untrusted unless you trusted it before, pass `--trust` (trusted for this run,
  if policy allows), or policy trusts it (`auto_trust_remotes`, below).
  `--worktree` carries the original folder's trust to its worktree for the run.

```bash
igni trust              # trust the current folder
igni trust ~/src/app    # …or another one
igni trust --revoke     # forget the decision; igni asks again
igni trust --list       # every folder you have decided about
igni -m "fix the build" --trust   # trusted for this run only
```

**Organisation policy.** Managed-only: honoured from the managed-settings file,
the group policy pack, or the environment. A `workspace_trust` block in
`~/.igni/config.yaml`, a project's config or on the CLI is ignored with a
warning.

```yaml
# managed-settings.yaml
workspace_trust:
  mode: trusted_remotes        # ask (default) | trusted_remotes | never
  trusted_remotes:             # shell wildcards; scheme, user and .git ignored
    - github.com/acme/*
    - gitlab.acme.internal/platform/*
  auto_trust_remotes: false    # true: matching remotes are trusted without asking (CI)
```

- `ask` — the person decides, per folder.
- `trusted_remotes` — only a folder whose remote matches may be trusted;
  any other (including one with no remote) stays untrusted, `--trust` and
  *Trust* are refused, and the prompt says why.
- `never` — every folder is untrusted.

`IGNI_WORKSPACE_TRUST_MODE` and `IGNI_WORKSPACE_TRUSTED_REMOTES`
(comma-separated) can only tighten: the mode applies when it is stricter than
the configured one, the remotes when no tier named any. An invalid policy
block fails closed (`never`).

## Organisation switches

Two `permissions` fields only an organisation sets. Each is honoured only
from the managed-settings file or the group policy; the same field in
`~/.igni/config.yaml`, a project's config or on the CLI changes nothing.
Either tier saying `false` is enough.

```yaml
# managed-settings.yaml, or a group policy's settings
permissions:
  allow_bypass: false     # bypassPermissions cannot be entered: not by --auto-approve, /bypass or a tool
  allow_terminal: false   # no window may open the interactive terminal
```

- `allow_bypass` (default `true`): `false` forbids the fully automatic
  `bypassPermissions` mode outright.
- `allow_terminal` (default `true`): `false` turns igni's interactive
  terminal off. `terminal_open` is refused with code `refused` and the
  sentence *the terminal is turned off by your organisation's managed
  settings (permissions.allow_terminal: false)*; terminals already open
  keep running until they close. Opening and closing a terminal
  are written to the audit log ([SECURITY.md](SECURITY.md#6-audit-logging)).
  In a cloud VM it does more: it also closes the terminals already open and
  refuses the composer's shell mode (`run_shell`), as the next section says.

### Terminal and files in a cloud VM

A cloud VM's **VM profile** says whether the people using it may open a
terminal and the project's files. It is set in the portal, on the profile, and
reaches igni signed, with the policy igni already reads every five minutes: a
change applies at the next read, with no restart. There is nothing to set in a
config file, and on a person's own computer there is no profile, so nothing
here applies.

| Off | Refused | Still works |
|---|---|---|
| **Terminal** | Opening, reattaching to, typing in and resizing a terminal, and `run_shell`. Terminals already open are closed. | The agent's own shell tool, with its usual approvals. |
| **Files** | The contents of the project's files: `read_file`, `read_file_bytes` and `search_code`. | The agent's own tools, attaching a file and seeing it in the chat, and `@`-mentions — so file and folder **names** stay visible (`complete_files`, `list_dirs`). |

- The rule holds for every client: igni's window, a program behind
  igni-client, and an extension's page (`processes.run`, `workspace.read`,
  `workspace.read_bytes`, `workspace.search`). The answer is a refusal with
  the sentence *the terminal is not available here* or *files are not
  available here*.
- `permissions.allow_terminal: false` still wins over a profile that has the
  terminal on.
- Until the first policy has been read, both are off. A read that fails keeps
  what was read last. A value igni cannot understand counts as off.
- An igni server from before this setting sends neither value: a person keeps
  the terminal and files, and an app's users have files only.
- `get_workspace_access` answers what holds now, and the
  `workspace_access_changed` push says when to ask again.

### Unchecked mode: `allow_unchecked`

`unchecked` is the mode with **no checks at all**: every tool call runs.
Turning it on removes, for that session:

- every approval prompt;
- the Bypass guard (`safety.bypass_guard`, rules and the Laya model);
- the protected paths (`safety.protected_paths`, `.igni/settings*.json`
  included) and the blocked commands (`safety.blocked_commands`);
- the confirmation list (`safety.require_confirmation`: `git push`,
  `pip install`, `docker run`, `terraform apply`, …);
- every `deny` and `ask` rule, and the per-category levels.

`PreToolUse` hooks still run, and so do the turn's limits. Every call made
in it is written to the audit log with `"mode": "unchecked"`.

It is closed unless something opens it, and only the person enters it: in
the app's mode picker, or with `/unchecked on` (`/unchecked off` leaves it).
It is never a starting mode — `permissions.mode: unchecked` starts in
`default` — and a scheduled task, an app's workflow (`approvals`) or the
agent itself cannot select it. Who may enter it:

- **Under an organisation**, every tier that reaches the machine must
  allow it. When igni is set up for an igni server (`api_url`, a signed-in
  person or `group_policy.required`), the group's verified pack must carry
  `allow_unchecked: true` — an org admin's switch on the group's page in
  the portal. A pack that is missing or does not verify allows nothing.
  Where a managed-settings file is deployed, it must itself say
  `permissions.allow_unchecked: true`. `allow_bypass: false` or a mode
  floor in either tier closes it too.
- **On a desktop with no organisation** (no igni server set up, no
  managed file) the person may enter it.

When the organisation stops allowing it mid-session, the next call is
decided in `default` (Ask) again.

## Air-gapped mode

One switch for a deployment whose network has no route out. Once set, igni
makes no connection outside the customer's network.

```yaml
# ~/.igni/config.yaml, a managed-settings file, or a group policy's settings
air_gapped: true

# Optional: a release mirror inside your network for the desktop app.
update_endpoint: https://releases.example.internal/igni/latest.json

# Desktop app only: the interpreter its backend runs on, provisioned by you
# (see "Providing the desktop runtime" below).
runtime_python: /opt/igni/venv/bin/python

# Optional: your own plugin marketplaces (local paths or internal git URLs).
plugins:
  marketplaces:
    - /srv/igni/plugin-marketplace
    - https://git.example.internal/tools/igni-plugins.git
```

Three ways to set it, any of which turns it on:

- **The key**, in `~/.igni/config.yaml`. A project's `.igni/config.yaml`
  may not set it (see below): it is ignored there, with a warning.
- **`IGNI_AIR_GAPPED=1`** in the environment (also `true`, `yes`, `on`). It
  only turns the mode on; an unset or false variable leaves the files' choice.
- **Managed settings or group policy**, for an organisation: `air_gapped: true`
  in the managed-settings file (`/Library/Application Support/igni/managed-settings.yaml`
  on macOS, `/etc/igni/managed-settings.yaml` on Linux,
  `%PROGRAMDATA%\igni\managed-settings.yaml` on Windows), which a user cannot
  override, or in a group's `settings` policy from igni server.

What it turns off:

| Flow | Without the switch | With `air_gapped: true` |
|---|---|---|
| Update check (PyPI) | `pypi.org`, every `update_check_ttl` seconds | No request |
| Desktop updater | `github.com/ignite-ember/igni-app/releases`, or `update_endpoint` | `update_endpoint` only; no request if none is set |
| Desktop first launch | Downloads uv, CPython, `igni-core` and the decision model | No download; the app runs on `runtime_python` (below), or refuses with a message naming it |
| Decision model (Laya, Hugging Face) | Downloaded on first use if not cached | Loaded only from the local cache, with the hub offline; refused with a message saying how to pre-seed it |
| Plugin marketplace at session start | Only `plugins.marketplaces`; `github.com/anthropics/claude-plugins-official` too if `plugins.default_marketplace: true` (off by default) | Not registered or refreshed; only local paths and `plugins.marketplaces` |
| `/plugin marketplace add`, `/plugin install`, `/plugin update`, the plugins panel, group-policy plugins | Any git URL | Local paths and hosts inside the network (below); others are refused before git runs |
| `igni ext install <url>` | Clones any git URL | Hosts inside the network only; others are refused before git runs |
| MCP servers reached by URL | Connected | Hosts inside the network only; others are refused as a failed connection |
| HTTP hooks | Sent | Hosts inside the network only; others are not sent and count as a failed hook |
| WebFetch, WebSearch (DuckDuckGo) | Asks before each request (`allow` to skip asking) | Denied; neither toolkit is built |
| Agno's run telemetry (`os-api.agno.com`) | Off; an explicit `AGNO_TELEMETRY=true` is honoured | Off; an explicit `AGNO_TELEMETRY=true` is overruled with a warning |
| OpenTelemetry export (`telemetry.otlp`) | None unless an administrator names a collector | Only to a collector inside the network; another is refused with a warning |

A host is **inside the network** if it is a local path or `file://`, loopback,
the host of `api_url`, `portal_url`, `update_endpoint` or `plugins.marketplaces`,
or listed under `network.internal_hosts` (exact hosts, or `*.suffix`
patterns):

```yaml
network:
  internal_hosts: ["git.acme.internal", "*.svc.acme.internal"]
```

A project's `.igni/config.yaml` and `config.local.yaml` may not set
`air_gapped`, `network`, `api_url`, `portal_url`, `update_endpoint` or
`plugins.marketplaces`: a repository is whoever wrote it, so it may neither
switch the mode off nor name a host as inside. Those keys are ignored there,
with a warning.

The plugin clone also has its own switch, independent of air-gapped mode and
off by default: `plugins.default_marketplace: true` has igni register
Anthropic's marketplace at session start, a clone from github.com. Air-gapped
mode ignores it.

`/plugin update` checks the URL a plugin was installed from (recorded in
`plugins.json` since this release; for older installs, the plugin's git
remote) against the same rule. A plugin with neither is not updated while
air-gapped: reinstall it from a local path or an internal host.

Not covered by the switch: what the agent runs as an ordinary program — shell
commands (`curl`, `pip`, `git`), MCP servers started as local processes, and
command hooks — and the model endpoints an administrator configures. Your
network limits those as it limits any program; run igni behind a deny-all
egress rule.

### Providing the desktop runtime

On first launch the desktop app downloads uv, CPython and `igni-core`,
which an air-gapped network cannot do. Provision them yourself and tell the app
where they are:

1. From your package mirror, install `igni-core[decisions]` at the app's
   version into a Python 3.12 interpreter, e.g.
   `python3.12 -m venv /opt/igni/venv && /opt/igni/venv/bin/pip install --index-url https://pypi.example.internal/simple "igni-core[decisions]==<version>"`.
2. Set `runtime_python: /opt/igni/venv/bin/python` in `~/.igni/config.yaml`
   or the managed-settings file, or `IGNI_RUNTIME_PYTHON` in the environment
   (which wins). No `IGNITE_EMBER_DEV` is needed. The app uses it as is and
   downloads nothing; an interpreter that is missing or cannot import
   `igni_core` is refused with a message naming the setting.
3. Pre-seed the decision model (next section).

### Pre-seeding the decision model

igni's decision model (Laya, `convaiinnovations/laya` on Hugging Face) answers
Bypass mode's last check and `host.decide`. Air-gapped, it is loaded only from
the local Hugging Face cache. On a machine that can reach huggingface.co, run
`HF_HOME=/tmp/laya python -m igni_core.prefetch_models` (with
`igni-core[decisions]` installed), then copy
`/tmp/laya/hub/models--convaiinnovations--laya` into the target machine's
cache (`~/.cache/huggingface/hub` by default), or set `HF_HOME` or
`HF_HUB_CACHE` to a local copy for the decisions service. A missing or
incomplete copy is refused with a message saying this; Bypass mode then
falls back to its rules alone and logs why, once.

The prefetch fetches the `typed-decisions` and `english` checkpoints
(about 1.6 GB). Air-gapped, `host.decide` then answers non-English text
with `english`. To give it Laya's `multilingual` checkpoint as well (about
600 MB), also run
`HF_HOME=/tmp/laya huggingface-cli download convaiinnovations/laya --include "multilingual/*"`
before copying. Online, the decisions service fetches it in the background
the first time a decision needs it, and `english` answers until it is there.

## OpenTelemetry

igni can send traces, metrics and logs to **your own** OpenTelemetry collector,
over OTLP. It is off by default and there is **no default endpoint**: with none
configured nothing is exported, and the OpenTelemetry SDK is not set up at all.
It needs the `otel` extra (`pip install 'igni-core[otel]'`; the desktop app
installs `igni-core[decisions,otel]`); without it a configured endpoint is
ignored with a warning.

```yaml
# The managed-settings file, or a group policy's settings — not ~/.igni/config.yaml
telemetry:
  otlp:
    endpoint: http://otel-collector.acme.internal:4318   # the collector's base URL
    protocol: http/protobuf        # or grpc (then the endpoint is the gRPC address)
    headers:                       # sent with every export, for the collector's auth
      authorization: Bearer <token>
    service_name: igni
    capture_content: false         # the default; see below
```

**Who may set it.** Only the managed-settings file, the organisation's group
policy, and the environment. The same block in `~/.igni/config.yaml`, a
project's `.igni/config.yaml` or on the command line is ignored with a warning:
a repository that could name the collector could send whoever opens it's
traces to a host of its choosing. The environment uses the standard variables,
and fills only what the organisation left unset:

| Variable | Field |
|---|---|
| `OTEL_EXPORTER_OTLP_ENDPOINT` | `endpoint` |
| `OTEL_EXPORTER_OTLP_PROTOCOL` | `protocol` (`grpc` or `http/protobuf`) |
| `OTEL_EXPORTER_OTLP_HEADERS` | `headers`, as `key=value,key2=value2` (values URL-encoded) |
| `OTEL_SERVICE_NAME` | `service_name` |
| `IGNI_OTEL_CAPTURE_CONTENT=true` | `capture_content` |

**Air-gapped.** Under `air_gapped: true` the endpoint must be inside the network
— loopback, a host igni is configured to use, or one in `network.internal_hosts`
— or nothing is exported and a warning says why. The endpoint must be an
`http://` or `https://` URL.

**How it is sent.** With `http/protobuf` igni posts to the endpoint's
`/v1/traces`, `/v1/metrics` and `/v1/logs`; with `grpc` the endpoint is the
collector's address, and an `http://` one is sent without TLS. Spans and log
records go in batches, metrics every 60 seconds. The exporters read the
standard `OTEL_EXPORTER_OTLP_CERTIFICATE`, `…_CLIENT_KEY`,
`…_CLIENT_CERTIFICATE`, `…_COMPRESSION` and `…_TIMEOUT` variables.

**What is exported.** Spans for each agent or team run, model call and tool
call (OpenInference's Agno instrumentation), and for each httpx request igni
makes — which carry the trace context (`traceparent`) to igni server, so one
trace follows a turn across the deployment. Span attributes: the agent or team
name, the model id and provider, token counts, timings, the tool name, the
outcome, igni's permission decision for a tool call
(`igni.permission.decision`: `allow` or `deny`), the session id, and on a run
span the organisation and producer (`igni.org.id`, `igni.producer.id`). A
model-call span carries the token counts the provider reports
(`llm.token_count.prompt`, `…completion`, `…total`), and the prompt cache's
`llm.token_count.prompt_details.cache_read` and `…cache_write` when it reports
them. A tool call to an MCP server carries the trace on too: the call's
`_meta` holds its `traceparent` (and `tracestate`), so a server that traces
joins the turn. Nothing is added while igni exports nothing. Four metrics:

| Metric | Type, unit | Attributes |
|---|---|---|
| `igni.agent.runs` | counter, `{run}` | `agent.name`, `igni.outcome` (`ok`, `error`) |
| `igni.agent.run.duration` | histogram, `s` | `agent.name`, `igni.outcome` |
| `igni.llm.tokens` | counter, `{token}` | `llm.model_name`, `igni.token.direction` (`input`, `output`, `cache_read`, `cache_write`) |
| `igni.tool.calls` | counter, `{call}` | `tool.name`, `igni.outcome` (`ok`, `error`, `denied`), `igni.permission.decision` |

`igni.llm.tokens`' directions (`igni.token.direction`) are `input`, `output`,
and the prompt cache's `cache_read` and `cache_write`. Each is the provider's
own figure: Anthropic's `input` leaves out the tokens the cache read and wrote,
so a Claude prompt is `input` + `cache_read` + `cache_write`; an
OpenAI-compatible or Gemini provider's `input` already includes its
`cache_read`, and it reports no `cache_write`.

**Sampling.** igni uses the OpenTelemetry SDK's default sampler,
`parentbased_always_on`, and honours `OTEL_TRACES_SAMPLER` and
`OTEL_TRACES_SAMPLER_ARG` for the traces it starts itself (the command line, a
scheduled run). A run the igni app started continues the app's trace, which
is always sampled, and the window's own spans are not sampled again. To cut
the volume of a busy deployment, sample at the collector (its tail-sampling
processor, for example) rather than in igni.

**What is not, unless `capture_content: true`:** prompts, responses, file
content, tool arguments and results, error messages and stack traces, and full
URLs. Spans keep only an allow-listed set of attributes; anything else the
instrumentation records is dropped before export. With `capture_content: true`
spans are exported as recorded — prompts, code and tool arguments included —
so set it only for a collector that may hold your source.

**Logs.** igni's own log records — every `igni_core` module's, INFO and up,
the lines its log file keeps; not DEBUG, and not other libraries' — go to the
same collector, each with the trace and span it was written in, so Grafana
links a log line to its turn. Each record's message is redacted before it is
exported: `Bearer`, `Basic` and `Token` credentials, JWTs, API keys (`sk-…`,
`AKIA…` / `ASIA…`, `ghp_…` / `gho_…` / `ghu_…` / `ghs_…` / `ghr_…`,
`github_pat_…`, `xox…-`, `AIza…`, `glpat-…`), the value of any `key=value` or
`key: value` whose key names a password, secret, token, API or access key,
private key, authorization, credential or cookie, and every URL cut to its
scheme, host and port (no path, query string or user). Each is replaced by
`[redacted]`. A message is cut at 8,192 characters. Attributes
are named, never copied from the record: `code.function.name`,
`code.line.number`, `code.file.path`, and an exception's `exception.type` —
its message and stack trace only with `capture_content: true`, redacted.

**The window's spans.** While igni exports, its status says so
(`status_update.telemetry.enabled`), and the igni app times what a person
waits for — a run to its first event and its end, each RPC, a command, an
approval, the page's load, an uncaught error by its type. The app hands
those spans to igni (`telemetry_export`, OTLP/JSON) and igni exports them
with its own pipeline, credentials and rules: the window never reaches the
collector. igni takes at most 512 spans a batch and 3,000 a minute, redacts
and cuts every string value to 256 characters, exports them as the window's
(`service.name` `igni-app`, `igni.app.host`) with igni's deployment
environment, and scrubs them like its own spans without `capture_content`.
The app's `user_message`, `command`, `hitl_response_batch` and `rpc_request`
carry the span's `traceparent`, and igni continues it: the run's spans, and a
server span per RPC (`rpc <method>`, with `rpc.system` `igni`, `rpc.method`
and the error code as `error.type`), are children of the window's — and
through igni's httpx calls, igni server's are too. `telemetry_export` itself
gets no span. It answers `exporting` (false drops every span), `accepted` and
`dropped`; a batch over either limit is dropped whole. Only igni's own window
may call it: any other connection (an extension, an SDK client) is refused,
and a program exports its own spans, if any, with the `OTEL_*` variables below.

**Extensions.** An extension's process igni starts is given the same
collector — `OTEL_EXPORTER_OTLP_ENDPOINT`, `…_PROTOCOL`, `…_HEADERS`, the
`…_CERTIFICATE` / `…_CLIENT_KEY` / `…_CLIENT_CERTIFICATE` / `…_COMPRESSION` /
`…_TIMEOUT` igni itself was started with, `IGNI_OTEL_CAPTURE_CONTENT` when
`capture_content` is on, and `OTEL_RESOURCE_ATTRIBUTES` with the manifest's
`service.version` — and no `OTEL_SERVICE_NAME`: it reports as its extension
id. While igni exports nothing, the process is told nothing, and a bundle
cannot name a collector of its own. Its sandbox may reach the collector's
host and port, and no other new host; under `air_gapped` only a collector
inside the network.

**The decisions service** (Laya, `python -m igni_core.decisions_server`)
exports when `OTEL_EXPORTER_OTLP_ENDPOINT` names a collector in its own
environment (it reads no settings), as `igni-decisions` unless
`OTEL_SERVICE_NAME` says otherwise, with the `otel` extra installed
(`igni-core[decisions,otel]`). The one a desktop backend starts is given the
backend's collector, or none — never one the backend refused. Each
`/v1/predict` and `/v1/decide` call is a server span (`POST /v1/predict`)
continuing the caller's `traceparent`, so igni → igni server → Laya is one
trace, with `igni.decisions.route`, `igni.decisions.checkpoint`,
`igni.decisions.priority` (`approval` or `extension`),
`igni.decisions.questions`, `igni.decisions.contexts`,
`igni.decisions.truncated`, `igni.decisions.outcome` (`ok`, `unavailable`,
`unauthorized`, `invalid`, `error`), `http.response.status_code`, and its
`igni.decisions.queue_time_s`, `igni.decisions.inference_time_s` and
`igni.decisions.load_time_s`. Any other status is its code as the outcome.
Metrics, each with the route, outcome and status code as attributes, and the
checkpoint and priority where the call has them:

| Metric | Type, unit | What it counts |
|---|---|---|
| `igni.decisions.duration` | histogram, `s` | Time to answer a call |
| `igni.decisions.queue.duration` | histogram, `s` | Time a call waited behind others for the model; approvals go first |
| `igni.decisions.inference.duration` | histogram, `s` | Time the model spent answering |
| `igni.decisions.model.load.duration` | histogram, `s` | Time a call waited for the model to load, recorded from 50 ms |
| `igni.decisions.questions` | counter, `{question}` | Questions asked of the model, times the contexts they were asked about |
| `igni.decisions.active` | up-down counter, `{call}` | Calls being answered or waiting now, by route only |
| `igni.decisions.model.loaded` | gauge, `1` | 1 once the model is loaded, else 0 |

The histograms' buckets run from 10 ms to 60 s. Its WARNING-and-up log lines
go too, redacted. Never exported: the contexts and questions asked, and
Laya's answers.

**Resource.** Every igni process reports `service.name`, `service.namespace`
(`igni`), `service.version` and `service.instance.id` (a random id for each
process, never the host's name); a deployment
environment named in `OTEL_RESOURCE_ATTRIBUTES` (`deployment.environment.name`,
or the older `deployment.environment`) is reported under both names.

This is not Agno's own telemetry. Agno posts a metadata event for every run to
`os-api.agno.com` unless told not to; igni sets `AGNO_TELEMETRY=false` in every
process before Agno is imported, passes `telemetry=False` to every agent and
team it builds, and hands the variable to the extension services it starts. An
explicit `AGNO_TELEMETRY=true` is honoured outside air-gapped mode, and
overruled (with a warning) under it.

## Environment Variables

Authentication is handled by `/login` — no API key environment variables needed for server-hosted models. The default model is set via `models.default` in your config, and agents can override it per-agent in their `.md` files.

> **Note:** BYOM API keys (OpenAI, Anthropic, etc.) are configured per model in your registry via `api_key_env`, `api_key`, or `api_key_cmd` — you choose the variable name yourself.

`IGNI_WORKSPACE_TRUST_MODE` / `IGNI_WORKSPACE_TRUSTED_REMOTES` tighten the
organisation's workspace-trust policy ([Workspace trust](#workspace-trust)).

`OTEL_EXPORTER_OTLP_ENDPOINT` and the other OTLP variables name your
OpenTelemetry collector, `OTEL_TRACES_SAMPLER` / `OTEL_TRACES_SAMPLER_ARG`
sample the traces igni starts, and `OTEL_RESOURCE_ATTRIBUTES` names the
deployment environment ([OpenTelemetry](#opentelemetry)). `AGNO_TELEMETRY` is
`false` unless set; `true` sends Agno's own run telemetry to `os-api.agno.com`,
and is overruled under air-gapped mode.

`IGNI_NODE` names the Node.js binary workflows run with (the desktop app
sets it to its own copy). When it is not a file, igni uses `node` from
`PATH`; with neither, running a workflow is refused with a message saying
Node.js is missing and where to get it ([Hooks](HOOKS.md#workflows)).

`IGNI_AIR_GAPPED=1` turns on air-gapped mode (above). A backend whose settings
say `air_gapped: true` sets it for the processes it starts, so igni's decisions
service follows the same switch. `IGNI_RUNTIME_PYTHON` names the desktop app's
provisioned interpreter (above).

**igni's decisions service** (Laya, for Bypass mode's last check and `host.decide`):

| Variable | Where | Meaning |
|---|---|---|
| `IGNI_DECISIONS_URL` | backend | The node's shared decisions service. Unset: a desktop backend starts its own on first use (needs `igni-core[decisions]`); a cloud VM (`IGNI_PROFILE=cloud`) starts none and downloads no model: it asks igni server's relay at `{api_url}/v1/decisions` with the VM's own token, and a server whose operator runs no decisions service (its `DECISIONS_URL` unset) answers 503 with `Retry-After`, so Bypass's last check is its rules alone, said once in the log. A service that would not start, could not be reached, or whose model will not load is not asked again for up to five minutes. |
| `IGNI_DECISIONS_TOKEN` | backend | The secret sent to that service. |
| `IGNI_DECISIONS_SECRET` | service | The secret the service requires; it will not start without one. |
| `IGNI_DECISIONS_WORKERS` | service | Laya copies answering at once (`--workers`, default 1). Each holds its own ~1.7 GB per loaded checkpoint and its own queue, approvals first; a call goes to the copy with the fewest callers. With more than one, torch's threads are split between them. |
| `IGNI_DECISIONS_APPROVALS_ONLY` | service | `1` (`--approvals-only`): load and fetch `typed-decisions` alone, for a pool that serves the Bypass guard; `english` and `multilingual` are never loaded, and an extension's `host.decide` is answered 503 with `Retry-After`. Read by `python -m igni_core.prefetch_models` too, which then fetches `typed-decisions` alone. |

Run the shared service with `python -m igni_core.decisions_server --host 0.0.0.0 --port 8730` (installed with the `decisions` extra). A backend image needs neither the extra nor torch.

**The project database.** A backend migrates a project's `state.db` itself when it is new or behind, so on a desktop there is nothing to do. Where a backend's volume is prepared ahead of time (the cloud), run `igni migrate` in the project directory (or with `--project-dir`, `--data-dir`) at provisioning: the backend then starts with a current database and never imports alembic.

## CLI Flags

```bash
# Model selection
igni --model igni-1.0-27b
igni --model <id>                    # any id your igni server's catalogue offers
igni --model gpt-4o                  # use OpenAI

# Safety modes
igni --no-web                # disable web access
igni --read-only             # reads files and the web; anything that changes is refused

# Display
igni --verbose               # display.show_routing + show_reasoning on (see display below)
igni --quiet                 # no workspace-trust notice; tool calls and routing off
igni --no-color              # disable colors

# Session
igni --continue              # resume the most recent session
igni --session-id <id>       # resume a specific session (an unknown id starts a new one, and says so)

# Direct execution
igni -m "add tests for auth module"   # non-interactive single task
cat src/auth.py | igni -p              # pipe stdin as context

# Workspace trust
igni -m "…" --trust          # trust this folder for this run
igni trust [--revoke|--list] # record, forget or list decisions
```

## Project Instructions (Hierarchical Rules)

igni loads project instructions from multiple levels, merging them top-down. This is similar to Claude Code's `CLAUDE.md` system.

### Rules Hierarchy

(Most general → most specific)

1. **User-level** — `~/.igni/rules.md` (global rules for all projects)
2. **Project root** — `igni.md` at the project root
3. **Subdirectory** — `igni.md` in any parent directory between the current working file and the project root

At each level, rules are merged additively. Subdirectory rules add specificity without overriding root rules.

### CLAUDE.md Compatibility

When `rules.cross_tool_support` is `true`, igni also reads `CLAUDE.md` files at every level (root and subdirectories), in addition to `igni.md`. If both files exist in the same directory, their contents are merged.

```yaml
# .igni/config.yaml
rules:
  cross_tool_support: true   # read CLAUDE.md files alongside igni.md
```

### Example

```
my-project/
├── igni.md                  # root rules (always loaded)
├── CLAUDE.md                 # loaded when rules.cross_tool_support: true
├── src/
│   ├── igni.md              # subdirectory rules for src/
│   └── auth/
│       ├── igni.md          # subdirectory rules for src/auth/
│       └── middleware/
│           └── handler.py    # ← working file
└── ~/.igni/rules.md         # user-level global rules
```

When editing `handler.py`, the merged context includes:
1. `~/.igni/rules.md` (user rules)
2. `my-project/igni.md` + `CLAUDE.md` (project root)
3. `my-project/src/igni.md` (subdirectory)
4. `my-project/src/auth/igni.md` (subdirectory, most specific)

### Root-Level Example

```markdown
# igni.md — Project: My API

## Stack
- Python 3.12, FastAPI, SQLAlchemy, PostgreSQL
- Tests: pytest with fixtures in conftest.py

## Conventions
- Use snake_case for all Python identifiers
- All endpoints must have OpenAPI docstrings
- Database models go in src/models/
- API routes go in src/routes/

## Important
- Never modify migration files after they've been applied
- The .env file contains production credentials — never read or log it
- Run `make test` to execute the full test suite
```

### Subdirectory Example

```markdown
# my-project/src/auth/igni.md

## Auth Module Rules
- All auth endpoints must validate JWT tokens
- Never log token values, only token IDs
- Rate limiting is required on all login endpoints
```

## Progress Tracking (TODO.md)

igni uses a two-level TODO system for persistent progress tracking across sessions.

### Two Levels

- **Root `.igni/TODO.md`** — high-level goals and milestones. Automatically loaded into agent context at session start. Tracks *what* needs to happen, not *how*.
- **Subdirectory `.igni/TODO.md`** (e.g., `my-project/src/auth/.igni/TODO.md`) — detailed implementation steps for that specific area. Not auto-loaded; agents read them when working in that directory.

The root TODO is the map. Subdirectory TODOs are the turn-by-turn directions.

### Example

**Root** (`.igni/TODO.md`):
```markdown
# TODO — Add authentication module

> Started: 2026-03-28 | Last updated: 2026-04-01

- [x] User model and migration
- [ ] Auth endpoints (login, logout, refresh)
- [ ] Integration tests
- [ ] API documentation
```

**Subdirectory** (`my-project/src/auth/.igni/TODO.md`):
```markdown
# TODO — Auth endpoints

> Last updated: 2026-04-01

- [x] POST /login — validate credentials, return JWT + refresh token
- [x] POST /logout — revoke refresh token in Redis
- [ ] POST /refresh — rotate refresh token, return new JWT
- [ ] Rate limiting on /login (5 attempts per minute)
- [ ] Add 401 response schema to OpenAPI docs

## Notes
Using PyJWT with RS256. Refresh tokens stored in Redis with 7-day TTL.
```

### TODO.md vs Agno Task Mode

| | `.igni/TODO.md` | Agno task mode (`spawn_team` with `mode="tasks"`) |
|---|---|---|
| **Lifetime** | Persistent — survives across sessions, commits, context resets | Ephemeral — exists only for the current team run |
| **Scope** | Big-picture progress across days/weeks | Task decomposition within a single run |
| **Visibility** | Human-readable file in `.igni/`, can be committed | In-memory, visible only during execution |
| **Who updates it** | Agents check off items as they work | Agno manages task state automatically |
| **Use case** | "Implement auth module" (multi-session) | "Write 3 test files in parallel" (one run) |

Both can be used together: TODO.md tracks the overall feature, Agno task mode orchestrates the work within each session.

## Permission Modes

Quick permission presets for common scenarios:

```bash
# Default — asks for writes and shell commands
igni

# Permissive — auto-allows edits, asks for shell
igni --accept-edits

# Strict — denies the agent anything without an allow rule, reads included,
# and asks before a hook your organisation's group policy ships runs
# (hooks.group: ask; headless, an unapproved one does not run)
igni --strict

# CI/CD — auto-allows everything (use with caution)
igni --auto-approve
```

`unchecked` has no flag: it is entered only from a running session, and only
where it is allowed — see [Unchecked mode](#unchecked-mode-allow_unchecked).

## Custom Agents

Drop Python files in `.igni/agents/` to add project-specific agents:

```markdown
# .igni/agents/deploy.md
---
name: deploy
description: Handles deployment to staging and production environments
tools: Bash, Read, Glob
color: cyan

tags: [deploy, infrastructure, devops]
---

You handle deployment operations.

## Rules
- Always confirm before deploying to production
- Run smoke tests after deployment
- Show the deployment plan before executing
```

Custom agents are auto-discovered and added to the agent pool. If no `model` is specified, the config default (`models.default`) is used. To override, add `model: <name>` — the name is resolved through the model registry.

## Custom Tools

Drop Python files in `.igni/tools/` to add project-specific tools. They are imported — run — only once the folder is trusted ([Workspace trust](#workspace-trust)):

```python
# .igni/tools/docker_helpers.py
from agno.tools import tool

@tool(description="Build and run the Docker dev environment")
def docker_dev_up() -> str:
    """Start the development Docker containers."""
    import subprocess
    result = subprocess.run(
        ["docker-compose", "-f", "docker-compose.dev.yml", "up", "-d"],
        capture_output=True, text=True
    )
    return result.stdout + result.stderr
```

Custom tools are available to all agents that have `ShellTools` or `PythonTools`.
