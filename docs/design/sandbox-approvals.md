# Sandbox approvals: an app's VM approves its own tool calls

Customer request D-FR2 (gap G3). An app runs workflows in its own cloud
workspaces (spaces). Today every tool call of its agents pauses until a
connected client approves it; the app's runner approves everything, because
the workspace is the app's own sandbox, and when the runner stops the agents
stall at their next call.

## What it is

An **approvals policy** for an app's VMs, one of three values:

| Policy | Permission mode it applies | What happens to a tool call |
|---|---|---|
| `ask` (default, today) | `default` (Ask) | A call that needs approval waits for a client. |
| `rules` | `dontAsk` (Strict) | The group's rules decide: allowed calls run, everything else is refused at once. Nothing ever waits. |
| `sandbox` | `bypassPermissions` (Auto) | Every call runs without asking; the VM is the boundary. The Bypass guard still stops dangerous-by-shape calls. |

* **Who sets it.** An org admin sets it on the app (portal, the app's page,
  inline). The app may set a space's own policy through the API, but never
  looser than the app's: the app's policy is the ceiling, and a space's
  effective policy is the stricter of the two (re-evaluated on every pack, so
  tightening the app tightens every space at once).
* **Per workflow run.** `run_workflow(name, args, approvals="sandbox")` runs
  that run's agent calls in the given policy, if the VM's policy admits it:
  a run is at most as permissive as its VM. Without a policy (a person's own
  igni) the ceiling is `ask`, so a run can only tighten.
* **Strictness order** is core's existing `MODE_RANK`: `rules` (dontAsk) <
  `ask` (default) < `sandbox` (bypassPermissions).

## Decision: `sandbox` is bypassPermissions applied by policy

igni has no separate "Auto" mode: the app's **Auto** *is* `bypassPermissions`
(`core/scheduler/run_mode.py`). So the choice was between inventing a new mode
and applying the existing one by policy. We apply the existing one, because:

1. **The guard comes with it, unchanged.** The Bypass guard (dangerous-by-shape
   rules + Laya) is keyed on `bypassPermissions`. A new mode would need its own
   guard wiring in every place the guard is threaded (main agent, sub-agents,
   spawned teams, workflow specialists) — a new way to forget it.
2. **The organisation's limits already bind it.** A group's
   `permissions.allow_bypass: false` and mode floor (`ModePolicy`) refuse
   `bypassPermissions` everywhere; the policy goes through the same clamp, so a
   group that forbids Auto also forbids a sandbox policy (the session starts in
   the strictest mode the group allows, logged).
3. **No model-facing change.** The model already knows bypass sessions and the
   guard's `Not run:` texts. Nothing new is said to the model.

`rules` is likewise the existing Strict (`dontAsk`), the one mode that never
asks anybody. "Only the person sets Auto" for scheduled tasks stays true:
those tasks are a person's; the policy is an org admin's, for an app's VM,
signed by igni server.

## What stays as it is

* **Deny rules, protected paths, blocked commands** win in every mode.
* **Secrets** stay blocked: a secret read is put to the guard in every mode,
  protected config paths are never written.
* **The Bypass guard** still runs on every non-read call under `sandbox`.
* **Network policy and VM secrets** are untouched (they are the VM's).
* **Read calls** never ask in auto mode (as today).

## When the guard stops a call and no client answers

Under a policy (`sandbox` / `rules`, or a run's own `approvals`), a call the
guard turns into an approval request waits for a client for the policy's
**guard wait** and is then declined, with the guard's existing text
(`Not run: this call needed the user's approval because it …, and nobody was
available to give it.`). The wait is set with the policy:

* `0` — decline at once;
* seconds — wait that long for a client (default **300**);
* `null` — wait for a client however long it takes (today's behaviour).

A client that attaches in time sees the request as usual and its answer
counts. Outside a policy nothing changes: a person's approvals never expire.

## Audit

Every call decided under a policy is written to igni's audit log as today
(`decided_by: mode`, `mode`, the call's tool and argument names, the guard's
judgment) plus a new `approvals` field naming the policy that approved it:
`sandbox, app <app_id>`, `sandbox, space <space_id> of app <app_id>`, or
`sandbox, workflow run <run_id>`. Where: the session id, on the VM the log
belongs to. igni server audits every change of the policy (who, from, to) on
the app and on each space.

## Delivery

igni server puts the effective policy in the signed group pack it serves the
app's and the space's VM: a top-level `approvals` claim
`{mode, set_on, guard_wait_seconds}`. igni reads it from the pack itself, never
from a settings file, so no project or user file can raise its own ceiling.
An igni older than this ignores the claim and keeps asking (the safe side).
The pack exists only for an app in a group: the portal says so and keeps the
setting off for an app without one.
