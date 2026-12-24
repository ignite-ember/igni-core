# Commands run as an unprivileged user in the guest

Status: built (Fleet guest image + guest agent; igni-core). Owner decision 2026-12-23: "Build it this release".

## Why

Before this, every command a person or an agent ran in a Fleet VM ran as root. igni ran there as root too. In Ask
mode a person approves their own agent's commands, so they could approve one that edits igni's files, its settings
or its process and so loosen their own permission mode, or switch on a mode their organisation's per-app setting
forbids. What stays enforced outside the VM (egress, volumes, other tenants, the server's audit, DocChain's access,
licences, the awake quota) was never at risk. The mode and the approvals inside the VM were.

## What changes

**One unprivileged user per image: `igni-agent`** (uid and gid 1000, locked password, no sudo, home
`/home/igni-agent`). Every command a person or an agent runs is this user's:

- igni's shell tool;
- the terminal;
- background processes;
- workflow runtimes;
- hooks;
- MCP servers igni starts;
- language servers;
- `git` igni runs in the workspace;
- the guest agent's `exec` for commands from the node API (`user: "agent"`).

**igni stays root**, and so does what it keeps: `/root` (its settings, plugins, credentials), `/run/igni` (its
token, its managed policy), `/opt/igni`, and the system. igni's own safety-decision model server stays root's too.

**What the agent user can and cannot do:**

| It can | It cannot |
|---|---|
| Read and write `/workspace` and its home | Write `/root`, `/run/igni`, `/opt/igni`, `/etc`, `/usr` |
| Run tools installed under `/root/.local/bin` before this image | List `/root` (0711) or read 0600 files (credentials, token) |
| Read the plugin code igni starts for it | See igni's or other root processes (`/proc` is `hidepid=invisible`), signal or ptrace them |
| Install and remove packages through the package helper | Use `sudo` (none) or give apt options |

## Pieces

1. **Image** (`image/rootfs/build_base.sh`): the user is created in the base with fixed ids. No package is added:
   `guest.py` writes the ACLs itself as the kernel's xattrs, so the pinned apt snapshot does not move.
   - It is in `docker`'s group, so a workspace's compose stack keeps working. **Docker is root-equivalent inside
     the VM**, so a profile whose users must not reach igni (an app's end-user spaces) turns Docker off
     (`IGNI_DOCKER=0` in its `docker.env`).
2. **Attach** (`guest.py` `AgentHome`).
   - **On every attach:**
     - the agent's home exists and is its own (0750);
     - `/root` is 0711;
     - `/workspace`'s top is the agent's, with a default ACL giving the agent `rwx`, so what root creates there
       (igni's in-place writes) is the agent's to change.
   - **Once per volume** (marker `/vol/agent-owner.json`, written last):
     - every workspace entry is `lchown`ed to the agent, never following links and staying on one filesystem;
     - every directory gets the default ACL;
     - the dotfiles a person kept in `/root` (`.ssh`, `.gitconfig`, `.config/gh`, ...) are copied, never moved,
       into the agent's home when it has none.
   - **Safe to interrupt:** nothing is deleted, so a hand-over cut short is finished by the next attach.
3. **Package helper** (`pkg_helper.py`, root, under the supervisor, socket `/run/igni/pkg.sock`).
   - **What it runs:** `apt-get` for update, install, reinstall, remove, purge, autoremove and upgrade, with a
     fixed set of harmless flags and package names (`name[:arch][=version|/suite]`). Options that change what apt
     reads or runs (`-o`, `-c`, `.deb` files, paths, unknown flags) are refused.
   - **Who may call it:** any local user. Every request is logged with the caller's uid (`/run/igni/pkg.log`).
   - **Wrappers:** `agent-bin/apt-get` and `apt` (first on the agent's PATH) send managed commands to it and run
     everything else as the agent. `agent-bin/sudo` passes `sudo apt-get ...` on and refuses the rest with a
     sentence saying why.
4. **Guest agent `exec`**: a `user` field (`agent` or `root`; absent is root). For the agent it sets the groups,
   then the group, then the user, in the child before exec, and fails rather than run as root when the user is
   missing.
   - The node agent sends `user: "agent"` for every command from its API and jobs.
   - Fleet's own maintenance (fsfreeze, resize2fs) stays root.
5. **igni-core** (cloud only, when the launcher sets `IGNI_AGENT_USER` and the user exists):
   - **Process spawning:** every subprocess igni starts is spawned as that user, with its home, PATH and groups.
     The few that must stay igni's are marked `privileged()`.
   - **The terminal's child** drops to that user after `fork`.
   - **File rights:** igni's own file tools (edit, create, write, notebooks, documents) and the file preview open
     files with that user's file-system ids and groups, switched for the calling thread alone
     (`agent_user/file_rights.py`: `setfsuid`, `setfsgid` and the raw `setgroups` syscall), so the kernel answers
     as it would for the person's shell, ACLs included, and a link in the project leads nowhere root's. The
     agent's memory folder (`~/.igni/projects/<slug>/memory/`) stays igni's, written by its resolved path. The
     files igni reads and writes on its own (instructions, rules, settings, hooks, MCP and LSP configs, the starter
     files `/init` writes, a rule "always allow" saves) keep igni's rights in its own places (its home,
     `/etc/igni`, `/run/igni`, its install) and take the user's anywhere else. A switch that fails refuses the
     operation. What they write in place in the workspace is the agent's to change, as before (the workspace's
     default ACL); a file root writes to a temp file and renames into place keeps the temp file's mode
     (`mkstemp`'s 0600 gives the agent nothing); igni writes nothing in the workspace that way, and
     `image/test/agent_user_check.sh` shows the difference.
   - **Custom tools:** a project's `.igni/tools/*.py`, its plugins' tools and the tools of a plugin the person
     installed are imported by a worker of that user (`agent_user/tool_process.py`, one per file, kept while the
     file is unchanged), not in igni's process. igni registers proxies with the same names, descriptions, schemas
     and flags (a test compares them with an in-process load field by field); a call goes to the worker over JSON
     lines and comes back with the same result, `ToolResult` media included, or the same error text. What a tool
     prints goes to stderr, not the protocol. The organisation's tools (the group policy's, a managed plugin's)
     and `~/.igni/tools` (root's own) still load in igni's process.
   - **Eval suites:** a suite's fixtures are copied, and its `setup_module` hook run, by a short process of that
     user (`agent_user/eval_setup.py`), into a work folder that is the user's: the hook is the project's code, and
     a fixture that links to one of root's files is refused as the person's own shell would refuse it.
   - **Without the user:** on a person's own computer, or an older image, nothing changes and one warning is logged.

## What a person notices

- **`whoami` is `igni-agent`**, and `sudo` says it is not available.
- **Installs:**
  - `apt-get install` works as before;
  - `pip install` installs into `~/.local` (pip falls back to `--user` by itself);
  - `npm i -g` goes to `~/.local` (`NPM_CONFIG_PREFIX`).
- **Old files stay put:** files they kept in `/root` before are still there, unchanged, and their keys and tool
  settings are copied into the new home once.
- **First wake after the upgrade:** it walks the workspace once to hand it over (seconds for most workspaces;
  longer for millions of files).

## Not covered

- **The VM is the wall.** Inside it a person should be free: the unprivileged user protects igni's own mode,
  approvals and policy from the commands it runs, not the outside world. What stays enforced outside the VM
  whatever happens inside (egress, volumes, other tenants, the server's audit, licences, the awake quota) does not
  rest on it.

- **Docker on:** with Docker on, the agent user can reach root through the daemon. Turn Docker off where that
  matters.
- **Project settings:** a project's own igni settings (`/workspace/.igni`) are the agent's to edit, as before. They
  cannot loosen managed or group policy, which igni reads from root-owned places.
