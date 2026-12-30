# Security

igni follows a defense-in-depth approach. Multiple independent layers of protection ensure that even if one layer is bypassed, others still guard against harm.

## Threat Model

igni is an AI agent that reads, writes, and executes code on behalf of the user. The primary threats:

| Threat | Risk | Mitigation |
|---|---|---|
| **Destructive commands** | Agent runs `rm -rf /`, `DROP TABLE`, force-push | Blocked patterns, confirmation prompts |
| **Sensitive file access** | Agent reads/writes `.env`, credentials, private keys | Protected paths list, file guards |
| **Prompt injection** | Malicious content in files/URLs tricks the agent | Tool output filtering, agent isolation |
| **Runaway recursion** | Agents spawn infinite sub-teams | Depth limits, agent caps, timeouts |
| **Data exfiltration** | Agent sends code to external services | Network restrictions, web access controls |
| **Supply chain** | Malicious agents or MCP servers | Agent loading from trusted directories, MCP approval |
| **Cost runaway** | Agent makes excessive API calls | Token limits, rate limiting, max tool calls |
| **A web page or local process driving the backend** | Browsers apply no CORS to WebSockets: any page could open `ws://127.0.0.1:<port>` and run tools | Origin allowlist and a per-launch token at the handshake (see [10](#10-the-backends-local-websocket)) |

---

## Security Layers

### 1. Permission System

Every tool call goes through permission checks before execution.

**Permission levels:**

| Level | Behavior | When to Use |
|---|---|---|
| `allow` | Auto-approve, no prompt | Read-only operations, safe commands |
| `ask` | Prompt user for approval | File writes, shell commands, git push |
| `deny` | Block entirely | Web access in sensitive projects |

**Default permissions:**

```yaml
permissions:
  file_read: "allow"             # no effect (see below)
  file_write: "ask"
  shell_execute: "ask"
  shell_restricted: "allow"       # no effect (see below)
  web_search: "ask"               # a request out of your network: asked each time
  web_fetch: "ask"
  git_push: "ask"
  git_destructive: "ask"          # force-push, reset --hard, etc.
```

`file_read` and `shell_restricted` are accepted and read by nothing, on
purpose. igni has no read tool — a file is read with `run_shell_command` — so
in the default mode `cat`, `ls` and `rg` ask like any other command, and a
headless `igni -m` cannot read a file unless something allows it. To let reads
run unasked, add allow rules (`permissions.allow`, or "Allow similar" at the
prompt), pass `--read-only` (below), or set `permissions.mode: plan`, where a
command runs without asking only if it is built entirely from read-only commands (`rg`, `cat`, `ls`, `git
diff`, …) and anything else is put to you. The default mode does not make that
exemption: a read nobody sees, next to `web_fetch`, is how a file leaves the
machine.

**Approval prompts:**

When a tool call requires approval (`ask` level), the user sees the full command and chooses a response:

```
 ◆ editor wants to run: npm test

  [y] Yes, allow once             — approve this specific invocation
  [a] Always allow                — permanently allow "npm test"
  [s] Allow similar               — permanently allow "npm *" (pattern)
  [n] No, deny                    — block this invocation

  Choice:
```

| Response | Persists | What It Does |
|---|---|---|
| Allow once | No | Approves only this exact call |
| Always allow | Yes | Adds this exact command to the allowlist |
| Allow similar | Yes | Adds a pattern (e.g., `npm *`, `pytest *`) to the allowlist |
| Deny | No | Blocks this call, agent can try alternatives |

"Always allow", "Allow similar" and a rejection with "remember" are saved as rules in the project's `.igni/settings.local.json` (in `~/.igni/settings.local.json` when igni runs with no project), in the same `permissions` shape as `settings.json`:

```json
{
  "permissions": {
    "allow": ["Bash(npm test)", "Bash(pytest *)"],
    "deny": ["Bash(touch forbidden.txt)"]
  }
}
```

A project's settings files are read only once the folder is trusted (see Workspace trust above). In an untrusted folder the rule is still written and the running session follows it, but no other session, and no later start, reads it until you trust the folder.

Pattern matching uses glob syntax. Exact entries come from "always allow", pattern entries from "allow similar". When a new command comes in, the rules are checked first, then the permission level from config.

**A rule covers one command.** A line of several commands (`a && b`, `a; b`,
`a | b`) is allowed only when every command on it is, and deny and ask rules
match any command on it: `Bash(rm *)` catches `cd build && rm -rf .`. One
exception: a pure filter directly after a `|` needs no rule of its own —
`head`, `tail`, `wc`, `sort`, `uniq`, `grep`/`egrep`/`fgrep`, `rg`, `cut`,
`tr`, `nl`, `jq` — as long as it only reads its input: no file operand, and no
option that writes (`sort -o`, `uniq IN OUT`), follows (`tail -f`), recurses
(`grep -r`), reads another file (`grep -f`, `jq --rawfile`) or runs a program
(`rg --pre`, `rg -z`, `sort --compress-program`). So `Bash(pytest *)` allows
`pytest -q 2>&1 | tail -20`, while `ls | tee x`, `cat x | sh` and
`ls | xargs rm` still need rules for `tee`, `sh` and `xargs`. The list is
fixed (`permission_eval/pipe_filters.py`); `tee`, `xargs`, `sed`, `awk` and the
pagers `less`/`more` are not on it. The command before the first `|` always
needs its rule, and a deny or ask rule naming a filter still applies to it.

**Permission modes (CLI shortcuts):**

| Mode | What It Does |
|---|---|
| `igni` (default) | Asks for writes and shell commands |
| `igni --accept-edits` | Auto-approves file edits, asks for shell |
| `igni --strict` | Denies anything without an explicit allow rule, including reads — it never asks about the agent's tools. Hooks your organisation's group policy ships run only once you approve them (`hooks.group: ask`), and not at all headless |
| `igni --read-only` | Reads files and the web, never changes anything: read-only shell commands, web search and URL fetches run without asking; edits and every other shell command are refused, not asked (see below) |
| `igni --auto-approve` | Auto-approves everything (use with caution) |

#### The last check before `--auto-approve` runs a call

Bypass (`--auto-approve`) still checks every non-read call before it runs:
rules for actions that are dangerous by their shape (deleting outside the
project, `curl | sh`, force-pushing, sending credentials off the machine…),
then Laya, a small typed-decision model, for what no rule names. A call
either flags is turned back into the ordinary approval prompt. A shell
command built only from the read-only allow-list (below) is a read: it runs
without going to Laya, unless it prints a private key or credential file
(`cat ~/.ssh/id_rsa`), which is asked about.

Reads are not checked, except a read of a credential or key file: a
private key, a cloud or registry credential, and igni's own key stores in
the home config directory — `~/.igni/config.yaml` (the model registry's API
keys), `~/.igni/credentials.json` (the cloud sign-in token) and their
backups. Reading one asks first, by a file read or a shell command alike; so
does a shell read of a glob over `~/.igni` or of the directory itself
(`grep -r key ~/.igni`).

Laya does not run inside the backend. It runs in **igni's decisions
service** (`python -m igni_core.decisions_server`), which brings torch and
the model's checkpoints:

- **On a desktop** the backend starts it on first use as its own process,
  on a loopback port, with a secret generated for that run; it exits when
  the backend exits (it watches the backend's process, and gives a call in
  flight three seconds), or after 15 minutes unused, and is started again
  when next needed. The desktop app installs it (`igni-core[decisions]`).
  Install fetches Laya's `typed-decisions` and `english` checkpoints (about
  1.6 GB); `multilingual` is fetched in the background the first time a
  non-English decision needs it, and `english` answers until it is there.
- **In the cloud** one service runs per node and every backend on the node
  points `IGNI_DECISIONS_URL` at it, sending `IGNI_DECISIONS_TOKEN` (the
  service's `IGNI_DECISIONS_SECRET`). The service answers approvals before
  anything an extension asks, across every backend it serves; it can run
  several Laya copies at once (`--workers`) or the approval checkpoint
  alone (`--approvals-only`). A cloud VM given no `IGNI_DECISIONS_URL`
  starts no service and downloads no model: it asks igni server's relay
  (`{api_url}/v1/decisions`) with its own token, and a server with no
  decisions service answers 503, so the rules decide (below). A refusal
  that will hold (the service would not start, cannot be reached, or its
  model will not load) is remembered for up to five minutes before igni
  asks again.

**Without Laya, the rules decide.** If the service cannot be started or
reached, or the model cannot load — including an install without the
`decisions` extra — a call a rule flags is still asked about, and anything
else runs. The backend logs a warning once per process saying why and that
installing `igni-core[decisions]` turns the model back on. A headless run
with nobody to ask refuses a flagged call with the reason.

#### What a read never gets past

Bypass (Auto in the app) lets the agent read files without asking, inside
the project or outside it, but never a secret: a read of one is always put to
you first (refused in a headless run). `read_document` reads a document
outside the project only in this mode, and refuses a key, a credential store
or igni's own settings outright, in every mode. This holds
for the file tools (`read_file`, `search_files`, `notebook_read`,
`notebook_read_cell`) and for a shell
command that prints, copies or packs the file — `cat`, `less`, `head`,
`tail`, `grep`, `rg`, `sed`, `awk`, `jq`, `sqlite3`, `cp`, `rsync`, `tar`,
`zip`, `base64`, `openssl`, `dd`, `vim`, PowerShell's `Get-Content`, and the
rest of the list in `core/hooks/secret_files.py`. Listing is not reading:
`ls`, `find`, `stat` and `list_files` on a folder that holds a secret run as
usual. Any other read-only command that prints a file (`git blame`,
`git diff`, `cut`, `sort`, `fgrep`) counts as a read of each file it names.
Names match whatever their case, and a Windows path's backslashes
read as slashes.

- **Environment files:** `.env` and `.env.*` — but not a template:
  `.env.example`, `.env.sample`, `.env.template`, `.env.dist` (or any name
  with an `example`, `sample`, `template` or `dist` part).
- **Private keys and certificates:** `id_rsa`, `id_dsa`, `id_ecdsa`,
  `id_ed25519` (and the `_sk` forms), `*.pem`, `*.key` (but not a Keynote
  document: a `.key` folder bundle or zip), `*.p8`, `*.p12`,
  `*.pfx`, `*.ppk`, `*.jks`, `*.keystore`, `*.ovpn`, `kubeconfig` and
  `*.kubeconfig`, GnuPG secret-key exports (`secring.*`, `*secret*.asc`,
  `*private*.asc`, `*secret*.gpg`, `*private*.gpg`), and everything in
  `~/.ssh/`, `~/.gnupg/`, `~/.password-store/` and `/etc/wireguard/`.
- **Files whose names say what they hold**, when they are data files (text,
  CSV, JSON, YAML, TOML, INI, XML, PDF, office documents, images, no
  extension) and not code or Markdown: backup and recovery codes
  (`Backup-codes.txt`, `github-recovery-codes.txt`), recovery keys
  (`BitLocker Recovery Key ….TXT`), a 1Password Emergency Kit, names ending in
  `password`, `token` or `api_key`, names containing `passwords` or
  `secrets`, and Bitwarden, 1Password and LastPass exports. So
  `passwords.csv`, `db_password.txt`, `secrets.yaml` and `token.json` are
  secrets; `password_reset.py`, `tokens.css`, `tokens.json` and
  `secrets_test.go` are not.
- **Password managers and keychains:** `*.kdbx`, `*.kdb`, `*.1pif`,
  `*.1pux`, `*.agilekeychain`, `*.opvault`, `*.psafe3`, `wallet.dat`,
  `*.keychain`, `*.keychain-db`, `~/Library/Keychains/`, the GNOME keyring
  (`~/.local/share/keyrings/`) and Windows' credential and DPAPI folders.
  So is a shell command that prints a keychain or a credential store:
  `security find-generic-password`, `find-internet-password`,
  `dump-keychain` and `export`, `secret-tool lookup`, `pass show`, `op read`,
  `op item get`, `bw get`, `gh auth token`, `gcloud auth print-access-token`,
  `aws configure get aws_secret_access_key`, `aws configure
  export-credentials` and `gpg --export-secret-keys`.
- **Browsers' passwords and cookies:** Chrome, Chromium, Edge, Brave,
  Vivaldi, Opera, Arc and Yandex profiles' `Login Data`, `Cookies`,
  `Web Data` and `Local State`; Firefox-family profiles' `logins.json`;
  `key3.db`, `key4.db`, `signons.sqlite` and `cookies.sqlite` anywhere; and
  Safari's `*.binarycookies` — `sqlite3` on any of them included.
- **Cloud, registry and tool credentials:** `~/.aws/credentials` and the SSO
  and CLI caches, `~/.azure/`, `~/.config/gcloud/`, `~/.oci/config`,
  `~/.config/doctl/`, `~/.docker/config.json`, `.dockercfg`,
  `~/.kube/config`, `~/.config/gh/hosts.yml`, `~/.config/hub`,
  `~/.config/git/credentials`, `.git-credentials`, `.netrc`,
  `~/.terraform.d/credentials.tfrc.json`, `.terraformrc`, `.vault-token`,
  `~/.huggingface/token`, `~/.cache/huggingface/token`, `~/.config/op/`,
  `.npmrc`, `.pypirc`, `~/.m2/settings.xml`, `~/.gradle/gradle.properties`,
  `~/.cargo/credentials`, `credentials.json`, `service-account*.json`,
  `client_secret*.json`, `*.token`, `.pgpass`, `.my.cnf`, `.mylogin.cnf`,
  `.s3cfg`, `.boto`, `.htpasswd`, and `/etc/shadow`, `/etc/gshadow`,
  `/etc/master.passwd`. A backup next to one (`credentials.bak`) counts, and
  so does a read of the folder that holds it (`grep -r x ~/.aws`).
- **igni's own config, credentials and settings:** `config.yaml*`,
  `config.yml*`, `credentials.json*` and `settings*.json*` directly inside
  `~/.igni` (or the legacy `~/.ember`), backups included
  (`config.yaml.bak-…`), written as `~`, `$HOME`, `${HOME}` or the full
  home path; a glob in that folder (`cat ~/.igni/*.yaml`) and the folder
  itself (`grep -r key ~/.igni`) count. A project's own `.igni/` and the
  rest of `~/.igni` (logs, databases) are ordinary reads.
- **Shell and REPL history**, which keeps whatever was typed at a prompt:
  `.bash_history`, `.zsh_history`, `.zhistory`, `.histfile`, `.sh_history`,
  `fish_history`, `.python_history`, `.psql_history`, `.mysql_history`,
  `.sqlite_history`, `.node_repl_history`, `.rediscli_history` and
  PowerShell's `ConsoleHost_history.txt`.

#### What `--read-only` does

It is plan mode's reads with no questions, for the whole session. Reading
covers your files and the web:

- **Runs without asking:** a shell command built entirely from the read-only
  allow-list — `cat`, `ls`, `tree` (without `-o`, `-R`, `--fromfile`,
  `--hintro` or `--houtro`), `head`, `tail`, `wc`, `rg`, `grep`, `find`
  (without `-exec`/`-delete`), `diff`, `stat`, `jq`, `file` (without `-C`),
  `sed` (printing only: `sed -n '1,80p'`, never `-i`, `w` or `s///`), `git status`/`log`/
  `diff`/`show`/`blame`/`ls-files`/`grep`/`branch` (listing), and pipes
  between them. igni has no read tool, so this is how the agent reads your
  working tree. Also `web_search`, `search_news`, `fetch_url` and `fetch_json`
  (each a search or a GET, sending nothing else); an extension's or MCP
  server's tools whose approved manifest says `readOnlyHint: true` and
  `destructiveHint: false`, whether they read their own data or the web
  (CodeIndex's `codeindex_cypher`, for one); the notebook readers; and
  `read_document`, which reads a document file (PDF, Office, OpenDocument,
  RTF, EPUB, email, notebook, iWork preview) inside the project.
- **Asked:** a `fetch_url`/`fetch_json` whose URL looks like it carries a
  secret or token (`?token=`, `?api_key=`, `$VAR`) — the same check Bypass's
  last check makes. Headless, with nobody to answer, it is refused.
- **Refused, not asked:** every other shell command — anything that writes
  (`>`, `sed -i`, `git checkout`), deletes (`rm`, `find -delete`), runs
  another program (`xargs`, `| sh`, `python3`) or reaches the network (`curl`,
  `git push`, `pip install`) — the edit tools, and an extension's or MCP
  server's tools that are not declared read-only (a tool that POSTs, files an
  issue or writes anywhere).
- **Air-gapped** (`air_gapped: true`), the web tools are still denied and
  never built; `--read-only` does not reopen them.

Reading the web unasked is a deliberate choice, and it has a cost worth
naming: a session that reads files and fetches URLs without a person looking
can, in principle, put what it read into a URL. The secret-in-URL check
catches the obvious shape, not every one. Where that matters, add
`--no-web` (or `permissions.web_fetch: deny`) to `--read-only`, or run
air-gapped.

The allow-list, not a list of dangerous commands, is the boundary: a command
nobody anticipated is refused. Deny rules still win over a read, and an ask
rule that names a read still asks.

Switching mode does not reopen it: `/plan off` or `/bypass` in a `--read-only`
session leaves the refusals in place, because the evaluator checks the flag
before the mode. `permissions.mode: plan` on its own is the softer version —
the same reads run, but other commands are put to you instead of refused.

When a call is refused the model is told why and what still works, rather
than receiving a bare refusal it will try to work around.

In a headless run (`-m` / `--pipe`) the agent submits its plan and the CLI
prints it before exiting, since there is no plan card to approve and no second
turn in which an approval could take effect.

### 2. Protected Paths

Files matching these patterns **cannot be written to**, regardless of permission level:

```yaml
safety:
  protected_paths:
    - ".env"
    - ".env.*"
    - "*.pem"
    - "*.key"
    - "credentials.*"
    - "secrets.*"
    - "id_rsa*"
    - "*.p12"
    - "*.pfx"
```

Protected paths are enforced at the tool layer — even if an agent tries to write to `.env`, the tool refuses, and so does a shell command that writes one through a redirect (`>`, `>>`, `&>`) or `tee`. The agent is informed why and can suggest alternatives.

igni's own settings files — a project's `.igni/settings*.json` and `.igni/config*.yaml` — are protected the same way whatever this list says: they carry permissions and hooks, and an agent that could write them could raise its own permissions. Only you change them.

Add project-specific protected paths:

```yaml
# .igni/config.yaml
safety:
  protected_paths:
    - ".env"
    - "production.config.yaml"
    - "terraform/*.tfstate"
    - "keys/"
```

### 3. Command Blocking

**Blocked commands** (always blocked):

```yaml
safety:
  blocked_commands:
    - "rm -rf /"
    - ":(){ :|:& };:"          # fork bomb
    - "mkfs"
    - "dd if=/dev/"
    - "> /dev/sda"
```

**Confirmation-required commands:**

```yaml
safety:
  require_confirmation:
    - "git push"
    - "git push --force"
    - "npm publish"
    - "pip install"
    - "docker run"
    - "terraform apply"
    - "kubectl apply"
    - "kubectl delete"
```

### 4. Agent Isolation

Each agent only gets the tools declared in its `.md` definition:

```yaml
# explorer.md — read-only tools only
tools: Glob, Grep, LS, Read, WebSearch
```

An explorer agent **cannot** call Write, Edit, or Bash — even if it tries. The tool registry enforces this at instantiation time. This means:

- A compromised agent prompt can't escalate to destructive tools
- Read-only agents are genuinely read-only
- You control the blast radius per agent

### 5. Orchestration Guards

Recursive sub-team spawning has configurable limits:

```yaml
orchestration:
  max_nesting_depth: 5           # max recursive sub-team levels
  max_total_agents: 20           # max agents per request
  sub_team_timeout: 1800         # seconds before sub-team times out
```

If limits are reached, the agent is informed and must proceed without sub-teams. These prevent:
- Infinite recursion (agent spawns agent spawns agent...)
- Resource exhaustion (too many concurrent agents)
- Hanging sub-teams (timeout kills stalled work)

### 6. Audit Logging

Every tool call writes one line to the audit log — the main agent's and every
sub-agent's, built-in, MCP and extension tools alike, whether it ran, failed or
was refused:

```yaml
storage:
  audit_log: "~/.igni/audit.log"   # the default
```

The file is JSON lines, appended to and never sent anywhere: it stays on the
machine, so an air-gapped install keeps it like any other file under `~/.igni`.
(In the cloud deployment, which keeps no log files, the same object is written
to standard output as the `audit` section of a JSON log record on the
`igni_core.audit` logger — see [CLOUD.md](CLOUD.md).)

**What a line holds:**

```json
{"timestamp": "2026-11-15T10:30:00.123456+00:00", "session_id": "a1b2c3d4", "agent": "igni", "tool": "run_shell_command", "status": "success", "details": {"decision": "allow", "decided_by": "rule", "mode": "default", "reason": "allow rule 'Bash(pytest *)' matched", "arg_names": ["command"], "duration_ms": 812.402}}
{"timestamp": "2026-11-15T10:30:02.004211+00:00", "session_id": "a1b2c3d4", "agent": "igni", "tool": "edit_file", "status": "blocked", "details": {"decision": "deny", "decided_by": "protected_path", "mode": "default", "arg_names": ["file_path", "new_string", "old_string"]}}
{"timestamp": "2026-11-15T10:30:05.517090+00:00", "session_id": "a1b2c3d4", "agent": "explorer", "tool": "web_fetch", "status": "error", "details": {"decision": "allow", "decided_by": "policy", "arg_names": ["url"], "duration_ms": 30001.7, "error_type": "TimeoutError"}}
```

| Field | Meaning |
|---|---|
| `timestamp` | When the line was written, ISO-8601 in UTC |
| `session_id` | The session the call belongs to (a sub-agent's call carries its parent session's id) |
| `agent` | The agent that made the call: `igni` for the main agent, the sub-agent's name otherwise |
| `tool` | The tool's function name (`run_shell_command`, `edit_file`, an MCP or extension tool's name) |
| `status` | `success` — ran and returned; `error` — ran and failed; `blocked` — refused before it ran |
| `details.decision` | `allow` or `deny` |
| `details.decided_by` | What decided: `rule` (a `permissions.allow` / `ask` / `deny` rule), `mode` (the permission mode, `--read-only` included), `policy` (nothing more specific — the tool's configured level), `hook` (a `PreToolUse` hook), `extension` (an extension's `PreToolUse` hook), `person` (an approval prompt answered, Bypass mode's last check's included), `protected_path`, `blocked_command`, `bypass_guard`, `vision_disabled` (a model reading a media file its turn named that it cannot see: a text-only model, or a vision model the file could not be attached for), `approval_binding` (a call the person approved whose arguments were no longer the ones they approved), `expiry` (an approval request nobody answered before it expired: its tier rule's `ttl_seconds`) |
| `details.mode` | The permission mode the call was decided in, when igni's permission evaluator was asked; on a sub-agent's call, only when its paused call was confirmed by the policy |
| `details.reason` | The permission evaluator's own reason — which rule or mode decided, or why the person was asked. Only when the evaluator was consulted, or when Bypass mode's last check asked the person: then only that it asked, never what it flagged |
| `details.arg_names` | The names of the call's arguments, sorted |
| `details.duration_ms` | How long the tool ran; absent when it never ran |
| `details.error_type` | The exception's type when it ran and failed; `McpUnanswered` for an MCP call its server never answered; `CancelledError` for a call stopped mid-run |
| `details.guard` | Laya's part when Bypass mode's last check asked it (the main agent's calls): `checkpoint` (`typed-decisions`), `latency_ms` (queueing included), `outcome` (`judged`, or `unavailable` when the rules alone decided) and `flagged` (whether the score reached the threshold). Never the call's text or the score's inputs |

A call paused for approval is written once, when it is settled: by the tool
hook when the person approved it and it runs (`decided_by: person`), or as
`blocked` by `person` when they refused it. A call Bypass mode's last check
put to a person, in igni's window or on an approver's phone
(`approvals.remote`), runs as decided by `person` when they allow it, not by
`mode`: Bypass only let it reach the check. Its `details.reason` says the
check asked, and the path or command it flagged stays out of the line like
every other argument. A paused call the policy settles without asking (a
deny rule, plan mode) is written as `blocked` by `rule` or `mode`. A
sub-agent's paused call that the policy confirms (an allow rule, or Auto
mode, including a switch to Auto while the call waits) runs with
`decided_by` `rule`, `mode` or `policy` and the mode it was confirmed in,
never `person`, unless Bypass mode's last check then put it to a person who
allowed it.

A person's approval is bound to the exact call it approves. Every approval
request carries `action_digest`, the lowercase hex SHA-256 of the RFC 8785
canonical JSON of `{"tool": <tool name>, "input": <arguments>}`; when the
person edits the arguments while approving, the approved call is the edited
one. A call whose arguments are not the approved ones is refused and written
as `blocked` by `approval_binding`: when the answer is accepted, if the
waiting call changed (in memory, or in the journal a restart read it back
from), and, for the main agent, just before the tool runs, if anything
rewrote it on the way (an extension's or a configured `PreToolUse` hook).
The model reads `Blocked: the arguments of '<tool>' changed after the person
approved it, so it was not run.`

**The window's terminal.** Opening an interactive terminal in igni's window
(`terminal_open`) and its end — closed, its shell exited, its chat deleted,
or igni stopping — each write a line with `agent: person`, `tool: terminal`, `status:
success` and an empty `session_id`. What was typed and what the shell printed
are never written.

```json
{"timestamp": "2026-11-26T09:12:00.501213+00:00", "session_id": "", "agent": "person", "tool": "terminal", "status": "success", "details": {"action": "opened", "terminal_id": "term-5f0c1d2e3a4b6c7d", "shell": "/bin/zsh", "cwd": "/Users/me/src/app"}}
{"timestamp": "2026-11-26T09:20:41.118020+00:00", "session_id": "", "agent": "person", "tool": "terminal", "status": "success", "details": {"action": "closed", "terminal_id": "term-5f0c1d2e3a4b6c7d", "shell": "/bin/zsh", "cwd": "/Users/me/src/app", "exit_code": 0, "duration_s": 520.617}}
```

| Field | Meaning |
|---|---|
| `details.action` | `opened` when the shell started; `closed` when it ended |
| `details.terminal_id` | The terminal's id, the same on both lines |
| `details.shell` | The shell it ran |
| `details.cwd` | The folder it started in: its chat's folder, or the folder igni was started in when the chat has none or its folder is gone |
| `details.exit_code` | On `closed`: the shell's exit code, negative for the signal that ended it; absent when unknown |
| `details.duration_s` | On `closed`: how long the terminal was open, in seconds |

An organisation turns the terminal off with `permissions.allow_terminal:
false` in the managed-settings file or the group policy
([CONFIGURATION.md](CONFIGURATION.md#organisation-switches)). In a cloud VM
the VM profile decides as well, for the terminal and for reading the
project's files, and turning the terminal off closes the ones already open
([CONFIGURATION.md](CONFIGURATION.md#terminal-and-files-in-a-cloud-vm)).

**What is never written.** The log keeps what an exported OpenTelemetry span
keeps when content is not captured ([CONFIGURATION.md](CONFIGURATION.md#opentelemetry)):
argument **values** are not recorded — only their names — because a command, a
path, a URL or a request body can carry a secret; a failure is recorded by its
exception type, not its message, which quotes whatever failed; a hook's or an
extension's refusal text is not recorded, since it may quote the call; and the
tool's result is never recorded. To see what a call did, read the session's
transcript, which stays on the machine too.

In a cloud workspace the named secrets an admin sets for the agents' shell
commands (`GET /v1/me/secrets`) are held in memory only, passed to each shell
command as environment variables, and replaced by `[secret:NAME]` in every
tool result and every line a command prints before the model, the hooks or a
log sees it ([CLOUD.md](CLOUD.md#secrets-for-the-agents-shell-commands)). A
person's own computer never asks for them.

**Rotation.** igni does not rotate or truncate the file; it grows until you
rotate it. Each line is appended with its own open-write-close, so an external
rotator (`logrotate`, `newsyslog`) can move or truncate the file at any time
without restarting igni: the next call starts a new file.

**When a write fails.** Writing never gets in the way of a call: a full disk, a
read-only mount or a permission error loses the line, not the call. Each lost
line is counted; igni logs a warning with the count on the first loss and at
every power of ten after it (`1 entry lost so far`, `10 entries lost so far`,
…).

Audit logs are useful for:
- Post-incident investigation
- Compliance requirements
- Understanding what the agent did and why
- Detecting anomalous tool usage patterns

### 7. MCP Security

**As server (IDE integration):**
- **stdio only** — no network exposure; only the parent process connects
- Permission system applies to all MCP tool calls
- Audit logging covers MCP calls
- MCP servers igni consumes are NOT exposed to IDE clients (no passthrough)

**As client (consuming external servers):**
- Project-scoped servers require approval on first use
- Environment variables keep secrets out of config files
- Tool filtering limits which agents access which MCP tools
- Each MCP server runs in its own process (isolation)
- While igni exports telemetry, a tool call's `_meta` carries the run's `traceparent` (the trace and span ids and the sampled flag, nothing of the call); with nothing exported it carries none

### 8. Hooks Security

Hooks extend the security model — they can add custom validation:

```json
{
  "hooks": {
    "PreToolUse": [
      {
        "type": "command",
        "command": ".igni/hooks/security-check.sh",
        "matcher": "Write|Edit|Bash"
      }
    ]
  }
}
```

See [Hooks](HOOKS.md) for examples: blocking destructive commands, protecting sensitive paths, enforcing test execution.

Hooks also run code. Your organisation's group policy can ship hooks, and they run on every member's machine outside the agent's permissions, so `--strict` does not stop them on its own. `hooks.group` (`run` / `ask` / `refuse`, default `run`) is your control over them. Only your own `~/.igni/config.yaml` and the command line set it, never the group policy, the managed file or a project. `--strict` sets at least `ask`, and in a headless run `ask` means a group hook you have not approved does not run. See [Your organisation's hooks](HOOKS.md#your-organisations-hooks-hooksgroup).

### Workspace trust

Opening a folder never runs its code or loosens safety until the person trusts it: an untrusted folder's tools, hooks, workflows, language servers, monitors, plugins and markdown-command shell tokens do not run, and its config cannot set `permissions.*`, `safety.*` or the mode, nor send a credential to a host it names (no model `api_key_cmd` or `api_key_env`, and a model it re-points keeps no key from your own config). igni server's token goes only to the origin of `api_url`, trusted folder or not. Decisions live in `~/.igni/workspace-trust.json`, keyed by path and git remote. Organisations set `workspace_trust.mode` (`ask` / `trusted_remotes` / `never`) from managed settings or group policy only, and managed permission values are final against every lower tier. See [Workspace trust](CONFIGURATION.md#workspace-trust).

### 9. Guardrails (AI Safety)

Built-in safety guardrails run as Agno pre-hooks on the person's message, before the model is called. A guardrail that triggers **refuses the whole message**: no model call is made, the turn ends with the reason (`Validation failed: ...`; a headless `igni -m` exits 1), and the agent never sees the message — it is not told and does not adjust. Rephrase, or turn the guardrail off, and send again.

| Guardrail | What It Checks | When It Triggers |
|---|---|---|
| **PII Detection** (on by default) | The person's message, for personally identifiable information (emails, phone numbers, SSNs, credit cards). Names reserved for examples pass: addresses at `example`, `example.com`, `example.net`, `example.org`, `.test`, `.invalid`, `.localhost` and their subdomains (RFC 2606, RFC 6761), and the fictional 555-0100 to 555-0199 numbers | Refuses the message before any model call, naming each kind it found and where (never the value): see [PII refusals](CONFIGURATION.md#pii-refusals) |
| **Prompt Injection** | The person's message, for injection attempts (e.g., "ignore previous instructions"). Tool output is **not** checked by this guardrail — igni wraps untrusted tool output in its own untrusted block instead | Refuses the message before any model call |
| **Moderation** | The person's message, via OpenAI's moderation API (needs `OPENAI_API_KEY` and the `openai` package) | Refuses a flagged message; refuses every message while it cannot reach the API, rather than let one through unmoderated |

```yaml
guardrails:
  pii_detection: true          # refuse a message that carries PII
  prompt_injection: true       # refuse a message that looks like an injection attempt
  moderation: true             # OpenAI moderation API
```

Guardrails work alongside (not instead of) the permission system and protected paths.

**Enterprise use:** Guardrails are especially valuable for teams where agents process user-provided content (URLs, files, pasted text) that could contain injection attempts or sensitive data.

### 10. The backend's local WebSocket

The desktop app and the web client talk to the backend over a WebSocket
on `127.0.0.1`, on a port picked at launch and published in
`<project>/.igni/backend.lock`. Loopback keeps the network out, but not the
person's own browser: browsers apply no CORS to WebSockets, so any page they
open could connect and drive an agent that has shell and file access. Two
checks run at the handshake, before the connection is upgraded
(`src/igni_core/transport/ws_auth.py`); a refused connection gets
`403 Forbidden` and a log line that names the reason (`foreign origin`,
`no token`, `wrong token`) but never the token.

**Origin, always.** A browser always sends `Origin`. Allowed: the Tauri
webview (`tauri://localhost`, `http://tauri.localhost`,
`https://tauri.localhost`) and loopback pages (`http(s)://127.0.0.1`,
`localhost`, `[::1]`, any port: the web client, the Vite dev server).
Everything else is refused: a DNS-rebound name, `null` (sandboxed iframes,
`file://`), and `vscode-webview://` now that the IDE plugins are gone. A
request without `Origin` comes from a non-browser client.

**A per-launch token, where the launcher made one.** The desktop app
generates 32 random bytes (base64url) at each launch of the backend:

| Step | How | Why that way |
|---|---|---|
| App → backend | `IGNI_WS_TOKEN` in the child's environment; the backend removes it from its own environment at start | Never on the command line, which `ps` shows; never inherited by the agent's shell commands, hooks or MCP servers |
| App → backend (preferred) | A pipe the child inherits, named by `IGNI_WS_TOKEN_FD` (`0` = the child's stdin): the app writes the token and a newline and closes it; the backend reads one line at start, closes the descriptor and drops the variable | The environment of a running process is readable by other processes of the same user (`ps eww`, `/proc/<pid>/environ`); a pipe read once is not. A descriptor that cannot be read stops the backend rather than leaving it without a token |
| App → its webview | The URL fragment, `index.html?ws=…#igni_ws_token=…` | A fragment is never sent to a server or written to a request log, and it survives reloads |
| Webview → backend | `Sec-WebSocket-Protocol: igni.v1, igni-token.<token>`; the backend answers `igni.v1` only | The one handshake field a page can set; unlike a query string it ends up in no log |
| A program on the same project | `ws_token` in `.igni/backend.lock`, which is then written owner-only (0600): a **different** token, the program token, which the backend mints | A script or the SDK attaches to the running backend instead of starting a duplicate, without holding the window's secret |

The backend compares with `hmac.compare_digest` and refuses a connection
without a token, with a wrong one, or from a foreign origin even with the
right one. `X-Igni-Gateway: control` does not stand in for the token: on a
desktop anybody can send that header.

**A backend started by hand.** (`python -m igni_core.backend --ws-port …`)
has no launcher to give it a secret, so it mints its own window token at
start, prints it once to stderr (one line, never written to disk) and
requires it from every window connection exactly as it requires the
launcher's. It also mints the program token and publishes it in the
lockfile as above, so `Local(project_dir)` attaches as a program without
the window token; `Local(url=..., token=...)` takes the printed one. A
local process of the same user that was not given the printed token is
kept out, as it is from the desktop's backend.

**Where there is no token.** In the cloud the backend listens inside the producer's VM, reachable only through the node agent's
vsock stream, and the gateway authenticates every client (an igni bearer
token) before it opens a stream; the gateway's own connections are marked
`X-Igni-Gateway: control` by the node agent, which strips that header from
every other stream. See [CLOUD.md](CLOUD.md).

**The account-only backend.** (`python -m igni_core.backend
--account-only`, which the desktop app starts when the person's group runs
igni in the cloud.) The same door: loopback, `Origin`, the launcher's
per-launch token. It writes no lockfile, so no program can attach to it. It
answers only signing in, the server, the plan and the status
(`ACCOUNT_RPCS`), judges each message's standing first, refuses a chat
message with the run gate's reason and every other call as `unavailable`,
and holds no session, agent, tool or extension a connection could reach.

**Development.** `IGNI_DEV_NO_WS_TOKEN=1` drops the token requirement (a
hand-started backend then takes no token at all, only the Origin check). The
desktop app honours it only in a debug build (`cargo tauri dev`) and strips
it from the backend's environment in a release build; the backend honours it
with a warning in its log. Never set it on a machine you use for real work.

**What a connection may do.** The token a connection offered decides its
standing (`Standing`, stamped on every message it sends by the transport,
never read from the message):

| Token | Standing | May |
|---|---|---|
| The launch secret, held by the desktop app and never written to disk | igni's **window** | everything |
| The program token, from the lockfile | a **program** | run sessions: prompts, cancelling, reading history and status, switching sessions and models, MCP connections, plan mode |
| An approver token the window minted (`/programs`) | an **approver** | what a program may, and answer approval requests, each for that once |

A program — and so the agent, whose tools run as the person and can read
the lockfile — decides nothing for the person (`backend/standing_policy.py`).
It is refused, before any handler runs:

- answering an approval request (`hitl_response`, `hitl_response_batch`,
  `approve_plan`), unless it is an approver;
- ending a run that waits on an approval (`cancel_run`, `cancel`) unless
  it is an approver: ending it refuses the approval. A run that is working
  it may still stop. This one depends on the session's state, so the
  orchestrator asks it of the session the message goes to; an extension's
  `chat.cancel` is held to it by the `chat.approvals` grant;
- a new message (`user_message`) into a session whose run waits on an
  approval, unless it is an approver: the message ends that run and drops
  its approvals, which refuses them. Nothing is dropped and nothing is
  queued. A session that waits on nobody it may still write to. It is the
  same check as the cancel's; an extension's `chat.post` into the session
  on screen is held to it by the `chat.approvals` grant;
- speaking for an extension (`caller`, `host_model`, `window_model`,
  `extension_service_token`);
- loosening a rule: the `/bypass` and `/accept` modes, a saved permission
  rule, workspace trust, plugins and marketplaces (`/plugin` too),
  extension settings, promoting an agent, `/eject`, and a shell command
  outside a run (`run_shell`);
- changing whom igni signs in to (`login`, `/login`, `/logout`,
  `set_server`, the cloud credential calls);
- minting or revoking approver tokens;
- the interactive terminal (`terminal_open`, `terminal_list`,
  `terminal_attach`, `terminal_input`, `terminal_resize`, `terminal_close`):
  it is the person's own shell. Even the window reaches only the terminals
  of the chat it names on the call, and their output is sent only to the
  windows that opened or reattached them, never to every connection.
- handing igni spans for the organisation's collector (`telemetry_export`):
  only the window's own timings go there; a program exports its own, if
  at all, with the `OTEL_*` variables.

An approver may do none of these either, except answer approvals, and only
for that once: an answer that would save a permission rule (`always`,
`similar`) or switch the permission mode before resuming is refused. The
person makes an approver token in igni's window (`/programs`) and gives it
to the program they chose. The backend keeps approver tokens in memory
only, so quitting igni forgets every one, and revoking them drops the
approvers connected with one. A desktop window attached to a backend it
did not start (through the lockfile) is a program too.

**Speaking for an extension.** An extension's page reaches igni through the
window that hosts it: the window forwards the page's calls with the
extension's id as `RPCRequest.caller` (`IgniClient.asExtension`), and the
page cannot choose it. But `caller` is a field of the message, so the backend
does not take it on trust (`MessageAdmission.refusal`,
`ExtensionRegistry.authorise_caller`):

| Rule | Where |
|---|---|
| Every message carries the connection it arrived on, stamped by the transport and never read from the message (`Message.from_client`) | `transport/websocket.py` |
| A `caller` is honoured only from igni's window, and only where the layer lets a connection speak for an extension: on the desktop, the window's connections; **in the cloud, only a connection the node agent marked `pages`** — a person's desktop, which frames the pages; on any other (`igni-client`, the gateway's control stream) `host_model`, `extension_service_token` and `ext.*` with a caller are refused before any handler runs | `Layer.connections_speak_for_extensions`, `Layer.extension_calls_need_page_mark` |
| The extension must be installed, and its page may call only its own `ext.<id>.*`, the host model, its service token, and base methods its manifest grants — never igni's pool-level calls (`attach_session`, `window_model`, the platform's) | `ExtensionRegistry.authorise_caller` |
| An answer that carries a secret or one extension's data — a page's service token, a host-model reply, an extension call's result — goes to the connection that asked, not to every client attached (`Message.to_client`) | `PoolReplier.reply`, `MessageDispatcher._reply` |
| A window's connection, and the window framing a page (`home_window`), are the server's to know | `window_model`, `host_model` handlers |

On the desktop the boundary against other software is the OS user: a process
that can read the lockfile can read `~/.igni/credentials.json` too, and
sandboxed extension processes are denied igni's ports (Seatbelt,
bubblewrap, AppContainer) whatever they can read. The window's own secret is not for
that boundary. It is for the agent: the agent runs as the person, so it can
read anything the lockfile holds, and the person's approvals mean nothing if
the agent can give them. The secret stays out of every file the agent's
tools can reach. Messages are not signed: the standing is the connection's,
decided once at its handshake, and a signing key would sit where the secret
does. In the cloud the page host is marked instead: the desktop asks the
gateway for a page-host stream, the gateway asks for it only after it has
verified a person's session, and the node agent strips `X-Igni-Gateway`
from every client's upgrade and adds `pages` on the gateway's word, as it
adds `control` to the gateway's own stream. igni reads the mark off the
handshake, never off a message. It hands out no power the person's token
did not carry — whoever holds it can drive their igni as a window already —
but makes speaking for an extension a deliberate, attested property of a
connection: a program that did not ask has no mark. The same mark is
required of a request for a page's files on igni's port
(`/.igni/pages/…`, `extensions/page_files.py`), which answers only with
igni's own `Host`, and only from the extension's own origin.

Host signals for a page's subscriptions (`host_signal`) are still broadcast
to every window: there is one subscriber per extension, shared by its pages
in every window, and its values are filtered by that extension's grants. In
the cloud they go to every connection of the person's own igni — their
desktop's windows and any program they connected — and every recipient is
the same person.

**Known, not yet closed.**

- In a cloud VM the backend listens on `127.0.0.1:8765` without a token,
  because the gateway authenticates every client before the node agent opens
  a stream. The agent's shell in that VM can reach the port too, and every
  connection there is a window; it can also send either mark itself,
  `control` or `pages`, and fetch page files. The fix is for the guest's
  bridge to hold a launch secret, as the desktop app does, which closes both
  marks at once, since both are read the same way, off the handshake.
- The agent can still edit what igni reads from disk: a permission rule or
  a hook in the project's `.igni/` files. In the default mode that write
  needs an approval; in the modes that skip asking it does not.
- A window's self-declared `client_id` on `typing` and its `window` on
  `window_model` are still taken from the message: within one person, a
  nuisance rather than a hole.

---

## Enterprise Hardening

### Managed Configuration

For organizations, administrators can enforce security policies that individual users cannot override:

```json
// /Library/Application Support/igni/managed-settings.yaml (macOS)
// /etc/igni/managed-settings.yaml (Linux)
// %PROGRAMDATA%\igni\managed-settings.yaml (Windows)
// The file is YAML; JSON, as here, is valid YAML too.
{
  "permissions": {
    "web_search": "deny",
    "web_fetch": "deny",
    "git_destructive": "deny"
  },
  "safety": {
    "protected_paths": [
      ".env*",
      "*.pem",
      "*.key",
      "terraform/*.tfstate"
    ],
    "blocked_commands": [
      "curl",
      "wget",
      "nc"
    ]
  },
  "models": {
    "allowed": ["igni-1.0-27b"]
  }
}
```

Managed settings:
- Cannot be overridden by user or project config
- Applied before any other config layer
- Set by IT/security teams via MDM or system configuration

### Managed MCP Servers

Control which MCP servers are allowed or required:

```json
{
  "mcp": {
    "required": ["corporate-tools"],
    "allowed": ["corporate-tools", "playwright", "github"],
    "denied": ["*-untrusted-*"]
  },
  "mcpServers": {
    "corporate-tools": {
      "type": "http",
      "url": "https://tools.internal.corp.com/mcp"
    }
  }
}
```

### Outbound connections by default

What an install nobody has configured contacts on its own, and why each one
is on or off. "On request" means only when the person asks for it; `air_gapped:
true` turns every one of these off ([CONFIGURATION.md](CONFIGURATION.md),
"Air-gapped mode").

| Connection | Default | Why |
|---|---|---|
| The model endpoints and igni server you configure | On | The product: nothing is configured, so nothing is contacted until you name one |
| Update check (`pypi.org`) | On, daily | How a fix reaches you: the Cyber Resilience Act asks for security updates to be on by default with an opt-out. `update_check_ttl: 0` turns it off |
| Desktop updater (`github.com/ignite-ember/igni-app/releases`, or `update_endpoint`) | On (desktop app) | The same reason; it checks with `update_check_ttl` (0 turns it off) and installs only a signed release, when you press Install |
| Desktop first launch (uv, CPython, `igni-core`, the decision model) | Once, at install | Installing the app; a pre-provisioned `runtime_python` skips it |
| Decision model (Laya, from Hugging Face) | On first use | Used by Bypass mode's guard and by extensions that ask; loaded from the local cache when it is there |
| Web search (DuckDuckGo) and URL fetch | **Asks each time** | A request the model decides on, out of your network: it waits for your yes. `permissions.web_search` / `web_fetch: allow` lets them run unasked; `deny` removes them |
| Anthropic's plugin marketplace (github.com) | **Off** | `plugins.default_marketplace: true`, or `/plugin marketplace add`, on request |
| Plugin, extension and MCP installs and updates | On request | Only what you install, from where you name |
| Agno's run telemetry | Off | Never on unless `AGNO_TELEMETRY=true` is set, and overruled when air-gapped |
| OpenTelemetry export | Off | Only to a collector an administrator names; igni's window, its extensions and its decisions service send to that collector or to none, and prompts, code and tool arguments stay out unless `capture_content` is on ([CONFIGURATION.md](CONFIGURATION.md#opentelemetry)) |

**The web asks, and that is decided, not provisional.** In the normal modes a
web search or URL fetch waits for a person's yes (`--strict` denies it unless a
rule allows it; `air_gapped` builds neither tool). `--read-only` counts
both as reading, so they run unasked there too (still asking about a URL that
carries what looks like a secret). Bypass (`--auto-approve`,
`/bypass`) means "do not ask me", so there both run unasked like every other
tool, keeping what Bypass always keeps: an explicit `deny` still wins, and its
last check still turns a fetch whose URL carries what looks like a secret or
token, or that the safety model flags, back into a prompt.
`tests/test_nothing_phones_home.py` pins both halves.

Nothing goes to Ignite Ember: there is no vendor-operated service in the path.
`tests/test_nothing_phones_home.py` holds the list of hosts the code may name
and fails the build on a new one; `tests/test_an_air_gapped_install_makes_no_outbound_call.py`
proves each row's air-gapped behaviour.

### Network Restrictions

```yaml
safety:
  network:
    allowed_domains:
      - "api.ignite-ember.sh"    # All igni services (models, CodeIndex, embeddings)
      - "github.com"
    block_all_other: true          # deny-by-default for network access
```

### CodeIndex Data Residency

For teams that can't send code to the cloud, self-hosted CodeIndex is planned for a future release. This will allow all code analysis and embeddings to stay on your infrastructure. See *Self-hosting* in the CodeIndex repository's `igni-integration.md` for details.

---

## Comparison with Claude Code

| Security Feature | Claude Code | igni |
|---|---|---|
| Permission tiers | allow / ask / deny per tool | Same, plus category-based presets |
| Protected paths | Via deny rules | Dedicated protected_paths list |
| Command blocking | macOS sandbox (Seatbelt) | Blocked patterns, confirmation prompts |
| Audit logging | Not built-in | Built-in to `~/.igni/audit.log` |
| Agent isolation | Tools per agent definition | Same — tools declared in `.md` |
| Depth limits | Sub-agents capped at 1 level | Configurable: depth, agent count, timeout |
| Managed settings | Enterprise policy files | Same — managed-settings.yaml |
| MCP security | Approval prompts, no passthrough | Same + tool filtering per agent |
| Hooks | PreToolUse/PostToolUse/Stop | Same events, same format |
| Guardrails | Not built-in | PII detection, prompt injection, moderation pre-hooks |
| Network control | Not built-in | allowed_domains, deny-by-default |
| CodeIndex | N/A | Self-hosting planned for data residency |

---

## Security Checklist

### For Individual Users

- [ ] Review default permissions — tighten if working with sensitive code
- [ ] Add project-specific protected paths for credentials, configs, state files
- [ ] Enable `require_confirmation` for destructive operations
- [ ] Review MCP servers before approving — understand what tools they provide
- [ ] Check audit log periodically: `~/.igni/audit.log`

### For Teams

- [ ] Commit `.igni/config.yaml` with team-agreed permission levels
- [ ] Add protected paths for production configs, secrets, infrastructure state
- [ ] Set up hooks for additional validation (security scanning, test enforcement)
- [ ] Use agent evals to verify agents don't escalate permissions after changes

### For Enterprise

- [ ] Deploy managed-settings.yaml via MDM/configuration management
- [ ] Self-host CodeIndex for code data residency (planned — coming soon)
- [ ] Restrict allowed MCP servers to approved list
- [ ] Enable network deny-by-default with whitelisted domains
- [ ] Review blocked command lists and confirmation requirements
- [ ] Set up audit log aggregation for compliance
