# Asks decided in DocChain

**Status:** built (CORE-3, CORE-4, CORE-5), with the gaps below. The person's
signature on a decision (DC-2) is not built: DocChain's ledger is trusted as
DocChain records it.

An agent's call the person must approve waits on a window today: a run
paused on an ask resumes only when a window answers it. In the cloud the
person is often not at a window, and their VM sleeps. So igni also records
each ask in DocChain, where it can be decided from the phone, the portal or
DocChain itself, and the decision wakes the run that asked.

```
igni (VM)                DocChain                  igni server
  ask raised ── publish ─▶ agent_action (pending)
                            ◀── approve (phone)
                            watch: decided ──────▶ approval_decided item
  ◀────────────────────────────────────────────── wakes the VM, delivers it
  reads the decisions ───▶
  checks them, continues the run
  the call runs
  result ── publish ─────▶ agent_action_result, built on the ask
```

It is off unless the group pack's `approvals` claim names the DocChain
project (`docchain_project`). The code is `src/igni_core/core/approvals/docchain/`
and `src/igni_core/backend/docchain_approvals.py`.

## Publishing an ask (CORE-3)

Every main-agent ask of tier 1 or higher, when it is registered
(`PendingRequirementsStore.observe_asks`), is kept in the project's
database (`docchain_asks`) and then published by a background loop
(`DocChainPublisher`), so an ask raised while DocChain is down waits there
and goes when it is back, with backoff (10 s, doubling, at most 15 minutes).

- **One document per ask.** Its `doc_id` is the ask's requirement id:
  publishing again republishes the same document. Its first version is
  written with `base_n: 0`; a retry whose first attempt wrote it and lost
  the answer finds the version there with the same content and takes it.
- **Type and fields.** `agent_action` (DocChain's `clients/types/agent_action.json`),
  with `tool`, `summary`, `input`, `action_digest`, `tier`, `nonce`,
  `chat_id` (the igni session), `run_id`, `requirement_id`, `started_by`,
  `policy_etag` and `expires_at` (24 hours after it was raised).
- **The binding is the content.** The version's content is the ask's id,
  tool, the call's digest, its nonce and its expiry as RFC 8785 JSON, which
  the version's hash commits to. igni reads it back before acting on a
  decision.
- **No secret is written.** A value under a key that names a secret
  (`password`, `token`, `api_key`, …), or shaped like a known credential
  (private keys, AWS, GitHub, Slack and OpenAI-style keys, JWTs, bearer
  tokens, passwords in URLs), goes in as `sha256:<hex>`
  (`secret_values.py`). Which detector igni should use in the end is still
  open; this one is local and conservative.
- **As whom.** As an agent, never as the person, with a token igni server
  issues for DocChain's URL, marked `X-DocChain-Actor: agent` and
  `X-DocChain-Acting-For: <the person>`. A person's igni asks for its own
  token (`actor=agent`, igni server's `docs/service-identity.md` §9.3): an
  app's kind for `agent-<user id>`, naming the person in `agent_of`. An
  app's VM writes as the app and a space's as the space, as before. With an
  igni server that issues no agent's token, a person's igni writes as the
  person and names nobody, since DocChain takes the header only from an app.

### Who decides

The pack's `approvers` when it names any, else the person whose run asked:
one approver for tiers 1 and 2 (rule `any`). Tier 3's two approvers come
later.

DocChain never lets the writer of a version decide it. The writer is the
agent (`app:agent-<user id>` for a person's igni, `app:<app id>` for an
app's VM), so the person may decide what their own igni asked, and the agent
never decides its own ask. Named approvers decide instead of the person;
from the signing tier up, whoever decides signs on their phone. DocChain
records the person beside the agent on each version (`acting_for`), and the
ask's `started_by` names them too.

## A decision settles the ask (CORE-4)

Two ways in, both reading DocChain itself rather than trusting what woke
igni:

- **igni server's `approval_decided` item**, from DocChain's extension,
  which wakes a suspended VM. The service-event inbox hands it to
  `DecisionIntake` before any extension sees it (`DocChainDecisionEvents`);
  it names only the document.
- **Every window attach**, for the session's published asks DocChain has
  not settled (`SessionOrchestrator.attach`): an item lost, or one taken
  while DocChain could not be read, is caught up there.

Checked before anything is done (`check.py`):

1. The version decided on is the one igni published: its content is the
   ask's binding exactly — id, tool, digest, nonce, expiry. Anything else is
   not acted on at all and logged as an error.
2. That version's decision state, as DocChain derives it from its ledger
   under the document's policy: `approved` approves, unless the ask has
   expired; `rejected`, `withdrawn` or `expired` declines; anything else
   waits. An ask past its expiry with no decision is declined.

**The first settling decision wins.** The ask is marked settled in
`docchain_asks` before the run is touched, in one conditional update, so two
items at once settle it once, and a later entry (a withdrawal after the
approval) never undoes a call that ran. If the run cannot be continued (its
session fails to load), the mark is taken back, and the next item or window
attach reads the decision again.

**As a window's answer.** An approval resolves the requirement through
`HitlController.resolve_batch` with `confirm`, a refusal with `reject`, run
by `RunController.continue_released`: the continuation needs no window, and
streams to any that is attached. Before it does, every attached window is
told the ask is answered (`requirement_resolved`, through
`RunController.announce_resolved`), as when one window answers for the
others: the decision was made on another device, so a window still showing
the ask's dialog closes it. The person's approval is bound to the call
as any approval is (`approved_actions.py`): the call runs only with the
arguments that digest to the ask's `action_digest`. An ask answered at a
window first is not waiting any more, and a later decision in DocChain
changes nothing.

### From the signing tier, only the phone allows it (CORE-6)

An ask at or above its `signed_from_tier` (the pack's
`approvals.require_signed_from_tier`, fixed when the ask is raised) is allowed
only through this intake: by a decision the person signed on their phone,
which DocChain (DC-2) takes unsigned from no one at that tier. A window's
answer goes through `HitlController.check_answers` first, and from that tier
up a `confirm` (once, always, similar, or with an edit) is refused with
`signature_required`; the ask keeps waiting. A batch with one such answer
answers none of it, as a refused edit does. The refusal says to approve it on
the phone, or, for an ask not kept for DocChain (no `docchain_project`,
nobody signed in, or a sub-agent's), that it can only be rejected. A window's
`reject` still answers: stopping a call is never the risk. Below that tier,
and with no signing tier, a window answers as before. Windows read
`signed_from_tier` from the request and show the phone in place of their
approve button.

**Not built yet (DC-2):** checking the approver's signature — the key
active, the approver's, fit for the tier, ES256 over the entry's JCS bytes —
before anything else. `check.py` is where it goes.

## What came of the call (CORE-5)

The tool hook tells `ApprovedActions` when an approved call has run, with
its start and end and whether it raised (`ApprovedActions.on_ran`). For an
ask in `docchain_asks`, igni records the outcome and publishes an
`agent_action_result` (`doc_id`: the ask's id with `.result`), its fields
`outcome` (`succeeded` or `failed`), `started_at`, `ended_at`, and its first
version declaring the ask's version as its source
(`sources.pins: [{doc_id, n, state: confirmed}]`). It is retried like an
ask. DocChain refuses it when the ask was rejected or withdrawn meanwhile
(the stop on red); the refusal is recorded (`result_state`) and not sent
again.

## Gaps

- DC-2, the signed decision, above: igni takes DocChain's word that an
  approval at the signing tier was signed. DocChain refuses an unsigned one
  there, so this holds against a DocChain with DC-2 only.
- A window's answer is not in DocChain's ledger. DocChain takes a decision
  only from an approver who did not write the version, and igni writes the
  ask as the person, or as an app, which is no approver; so the CORE-6 issue's
  "recorded for the person, unsigned, with `basis: desktop`" cannot be
  written as a decision. A call allowed at a window shows in DocChain as its
  result, built on an ask still pending; a call stopped at a window shows
  nothing, and its ask stays in the approvers' lists until it expires. Saying
  so needs a field on `agent_action_result`, such as `answered_on`, in
  DocChain's type and here.
- Who decides on a person's VM, above.
- Sub-agents' asks are not published yet: only the main agent's. From the
  signing tier up, a sub-agent's ask can only be rejected.
- An `approval_decided` item taken while DocChain cannot be read is not
  retried by itself: the next window attach reads it.
- The output itself is not linked (`output_ref` is left empty).
