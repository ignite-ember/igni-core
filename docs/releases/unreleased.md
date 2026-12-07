# Unreleased

What is merged on main since the last release. At the release it moves into `docs/releases/v<version>.md`.

1.0.21 is the latest release ([v1.0.21.md](v1.0.21.md)).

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
