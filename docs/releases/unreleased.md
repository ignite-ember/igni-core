# Unreleased

What is merged on main since the last release. At the release it moves into `docs/releases/v<version>.md`.

1.0.21 is the latest release ([v1.0.21.md](v1.0.21.md)).


## The cloud's usage ledger merges again

- **A session's tokens are no longer lost in the cloud.** The merge that keeps a run's tokens read the stored row
  through the scoped reader with an id that was already scoped, so the scope landed twice, the row was not found, and
  a write carrying an older ledger dropped the runs a newer one had counted. The read now uses the id as it is. The
  reported usage figures change slightly, because they are now the merged ones, as they always were on a desktop.

## Sandbox approvals

- An app's VM approves its own tool calls by the policy its org admin sets on the app in igni server (customer
  request D-FR2, `docs/design/sandbox-approvals.md`). The signed pack's `approvals` claim is `sandbox` (the VM's
  sessions start in Auto, `bypassPermissions`: every call runs with no client, and the Bypass guard's rules and Laya
  still stop a dangerous one), `rules` (Strict, `dontAsk`: the rules decide, nothing waits) or absent/`ask` (as
  before). The organisation's limits still clamp it: a group with `allow_bypass: false` keeps the VM in Ask. A call
  the guard stops under a policy waits five minutes for a client, then is declined with the guard's existing text.
  A claim igni cannot read means ask. No model-facing text changed.
- `run_workflow` takes `approvals` (`ask`, `rules`, `sandbox`): the run's agent calls are decided in that policy
  instead of the session's mode, and the guard still runs. A run is at most as permissive as its VM's policy (`ask`
  without one) and the organisation's mode limits; a looser one is refused before the run starts.
- Every tool call decided under a policy names it in its audit entry (`approvals`: `sandbox, app <id>` or
  `sandbox, workflow run <id>`).

## Workflows

- A workflow `agent()` call the provider refuses now fails with the provider's own reason. The run came back from
  Agno as an error and the bridge read the error text as the answer: a `schema` call reported "the answer is not
  JSON: Expecting value", and a call without `schema` returned the error text as if the agent had answered it
  (customer report D-B3). A refused schema now reads `schema refused by the provider: <reason>`, anything else
  `agent call failed: <reason>`.
- A `schema` with an object that lacks `"additionalProperties": false` is refused before a Claude connection is
  called, naming each such object by its JSON Pointer. The schema is not rewritten to add it: that would change
  what the model is asked for and may answer. OpenAI-style connections are unchanged. See `docs/HOOKS.md`.
- A workflow run can be read back, and followed from any point (customer request D-FR1). A client that opened the
  session while a run was going saw every `workflow_event` after it attached and nothing before: for the 32 minutes
  of an `agent()` call already under way it could not tell a run existed, nor which phase it was in. Three new RPCs,
  each on the session:
  - `get_workflow_run(workflow_run_id)` — the run as far as it has gone: `name`, `args`, `state` (`running`,
    `cancelling`, `completed`, `failed`, `cancelled`, or `interrupted` when igni stopped before the run reported an
    end), `current_phase`, every phase, every `agent()` call (label, agent, state, timings, prompt and result
    previews, error), the `log()` lines, `result` or `error`, and `last_seq`.
  - `list_workflow_runs()` — the session's runs, newest first: id, name, state, started, ended, current phase,
    `last_seq`.
  - `list_workflow_events(workflow_run_id, since=0)` — the run's events after `since`, as the pushes carried them,
    up to 1000 at a time, with the run's `state`, `last_seq` and `more`.
- Every `workflow_event` record carries `run_seq`: its place in the run, from 1, with no gaps or repeats, the end igni
  adds itself included. The runtime's own `seq` is unchanged (it skips the `agent_request` lines and is `-1` for that
  end). A late client reads the run, then takes only the pushes with a `run_seq` past `last_seq`; after a reconnect it
  reads `list_workflow_events` from the last one it saw.
- A run's pushes are addressed to the session the run was started in. They were stamped with whichever chat the
  backend showed when each was sent, so after the window opened another chat a client following the run's own
  session lost them, and the window drew them in the other chat.
- Retention is bounded: a session keeps its last 50 runs (starting another drops the oldest ended run's events from
  the session's log; a live run is never dropped), and a run keeps its first 2000 `log` lines; later lines still
  reach the windows watching, without a `run_seq`, and are not kept. Every other event of a kept run is kept, so a
  read never has a gap. A live run is read from its own records, an ended one from the session's log, in SQLite on
  the desktop and in PostgreSQL in the cloud; a run whose igni restarted before it ended reads as `interrupted`.
- The host object model does not model the reads yet (*Not reachable*, `workflow_runs`): an extension hears each
  event of a run as `workflows.changed`.
