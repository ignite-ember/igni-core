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

* **Who sets it.** An org admin, on the app (portal, the app's page, inline).
  One setting: it holds for the app's VM and for every space's. The app
  reads it (`GET /v1/apps/{app_id}/approvals`) but cannot change it.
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

Fail safe: in an unattended session — under a policy (`sandbox` / `rules`,
or a run's own `approvals`), or in Auto or Strict however it was set (a
person's `/bypass`, a scheduled task set to Auto) — a call the guard turns
into an approval request is **declined at once** when no client is connected,
with the guard's existing text (`Not run: this call needed the user's approval
because it …, and nobody was available to give it.`); a sub-agent's pause ends
its run the same way, and a main agent's pause is refused with the guard's text
when one of its rules names the danger, otherwise with the sub-agent's outcome. Nothing waits on a person who is not there. The agent
goes on with the rest of its work; the dangerous call never runs unapproved.
A client that is connected sees the request as usual and its answer counts:
under a policy it waits **five minutes**, or the pack claim's own wait
(`guard_wait_seconds`: seconds, `0` declines at once, `null` waits for the
client), and is declined as soon as the last client leaves. igni server does
not set a wait. In Ask a person's approvals wait until they are answered, or
until they expire (below).

An approvals claim igni cannot read (an unknown mode, a newer shape), or a
pack without one, means `ask`: today's behaviour.

## The tier of an ask

The `approvals` claim may also carry `tiers`, an ordered list of
`{match, tier}`, and `require_signed_from_tier` (1 to 3). `match` is a
permission category (`shell_execute`, `git_destructive`, … — the keys of
`PermissionsConfig.CATEGORY_FUNCTIONS`) or a rule written as the permission
rules are (`Bash(rm *)`, `edit_file`), matched as they are; the first rule
that matches an ask gives its `tier`, 0 to 3. An ask no rule matches is tier
1, and so is an ask whose rule says 0 (logged at debug). A tier is a label:
it never changes whether a call is asked, allowed or refused, and a change to
the tiers alone does not move a session's mode. A rule igni cannot read is
logged and left out, and a `require_signed_from_tier` it cannot read is read
as absent; neither takes the policy down. Every ask keeps the pack's
`require_signed_from_tier` as it was raised (`signed_from_tier` on its
request and in its journal row), and an ask published to DocChain carries it
in its fields: DocChain then refuses an unsigned approval or rejection on it
from that tier up. igni's own windows hold to it too (CORE-6): from that
tier up a window's `confirm` (once, always, similar, or with an edit) is
refused with `signature_required` and the ask keeps waiting for the decision
signed on the phone, which igni reads from DocChain
(`docchain-approvals.md`, "From the signing tier, only the phone allows it").
A window's `reject` still stops the call.

## When an ask expires

A tier rule may also carry `ttl_seconds` (a whole number, 1 or more): how
long an ask the rule matches waits for a person (CORE-7). Every ask carries
`expires_at`, in Unix seconds, on its request and in its journal row, fixed
when it is raised: then plus the matching rule's `ttl_seconds`. A rule without
one, and an ask no rule matches, takes the default: 24 hours in a pack that
names a `docchain_project` (what an ask published there always had), and
otherwise no expiry, so the ask waits until it is answered as before. A
`ttl_seconds` igni cannot read is logged and read as absent; the rule keeps its
tier. An absent `ttl_seconds` is left out of the section `policy_etag` hashes,
so a pack without one names its asks as it did before.

Once an ask's `expires_at` passes it is declined as a guard ask is when its
wait runs out: the call does not run, every window is told the ask is resolved,
and the model reads `Blocked: the approval request for '<tool>' expired before
anyone answered it.` The audit writes it `blocked` by `expiry`. The main agent's
asks, and a sub-agent's read back after a restart, are declined by a loop over
the project's journal (`backend/ask_expiry.py`), which tells the platform when
the next one expires so a suspended VM is woken for it; in a paused run where
other asks still wait, the expired one waits refused for their answer. A
question a run waits on in this process (a sub-agent's, the Bypass guard's) ends
by its own wait, which `expires_at` bounds. An ask kept for DocChain is settled
there first (`docchain-approvals.md`, "An ask expires").

Every approval request carries its `tier` and `policy_etag`: the pack's ETag,
or, for a pack that came without one, the SHA-256 hex of its `approvals`
section as RFC 8785 canonical JSON. Both are fixed when the ask is raised and
kept in its journal row, so a waiting ask keeps them when the pack changes:
on every window it is shown to, and after a restart.

## Asks decided in DocChain

The `approvals` claim may also name `docchain_project`, the DocChain project
asks go to, and `approvers`, the igni user ids who decide them. With a
project, every ask of tier 1 or higher is also published to DocChain, so it
can be decided from anywhere, and a decision recorded there settles it as a
window's answer would: `docs/design/docchain-approvals.md`. With `remote:
true` as well, an ask nobody here can answer (a scheduled run with no window
open, a session under an unattended policy nobody is connected to) waits for
a phone instead of being refused, when igni server lists one for someone who
decides it: the named `approvers`, else the person (CORE-8). A call allowed
this way is written to the audit as decided by a person
(`decided_by: person`), Bypass mode's last check's asks included. None of
them changes a session's mode; `remote` off is left out of the section
`policy_etag` hashes.

## Which pack is in effect

The latest one that verifies for whoever is signed in, read when a session
starts, when a run asks for its own policy, and after every pack check. A
fresh VM loads its settings before its token exists: the pack cannot be
matched to anybody yet, so a step waits for the token and the first pack
(`group_policy.first_pack_wait_seconds`, two minutes) before any of its calls
is decided, and runs in the pack's mode. Past the wait it decides in Ask and
logs an error; the session moves to the pack's mode as soon as the pack
lands. A VM whose pack is on disk and verifies starts in it at once. A session that already exists is moved as a
session starting then would be, a run in flight moves with it, and a run
granted more than the VM's policy allows now loses the grant. A settings
load that does not read the pack changes nothing. The organisation's limits
clamp every tool call of a running session as they are now.

## Audit

Every call decided under a policy is written to igni's audit log as today
(`decided_by: mode`, `mode`, the call's tool and argument names, the guard's
judgment) plus a new `approvals` field naming the policy that approved it:
`sandbox, app <app_id>` or `sandbox, workflow run <run_id>`. Where: the
session id, on the VM the log belongs to. igni server audits every change of
the policy on the app (who, from, to).

## Delivery

igni server puts the app's policy in the signed group pack it serves the
app's and its spaces' VMs: a top-level `approvals` claim `{mode, set_on}`.
igni reads it from the pack itself, never from a settings file, so no
project or user file can raise its own ceiling. An igni older than this
ignores the claim and keeps asking (the safe side). The pack exists only for
an app in a group: the portal says the policy takes effect in one.
