# Unreleased

What is merged on main since the last release. At the release it moves into `docs/releases/v<version>.md`.

## A pack that lands late reaches the session, and the group is fresh for every step

A session's permission mode was written once, when it started, so a signed
group pack that landed a moment later — the normal case for a client that
connects as soon as its VM is running — never reached it: the session kept
asking for every tool call, and so did every workflow run started inside it.

- The policy in effect now decides. A pack that lands moves a session that
  already exists to the pack's mode (`sandbox` → `bypassPermissions`), moves a
  run in flight with it, and audits its calls as `sandbox, app <id>`. A
  changed policy moves the session's evaluator and releases approvals waiting
  on the old mode; an unchanged policy leaves the person's own mode alone. A
  run granted more than the VM's policy allows loses the grant.
- Fail safe as before: a pack that is missing or does not verify is no policy,
  and the session asks.
- The group in effect is re-checked before every agentic step — one agent run
  (a chat turn, a headless turn, one workflow `agent()` call), not every tool
  call. On disk, the roots the agents load from are fingerprinted and the pools
  rebuilt when they differ; with igni server, the pack is asked for once,
  conditionally (a 304 and no download when nothing changed), bounded at three
  seconds. A server that cannot be reached leaves the cached group in effect
  and the poller catches up.
- No wire change: `StatusUpdate.permission_mode` already carries the live mode,
  so a runner can refuse an unattended run that would ask.
