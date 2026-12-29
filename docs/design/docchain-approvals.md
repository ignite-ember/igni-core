# Asks decided in DocChain

**Status:** built (CORE-3, CORE-4, CORE-5, CORE-6, CORE-7, CORE-8, CORE-11),
with the gaps below. From an ask's signing tier, igni checks the phone signature on
DocChain's approval itself (CORE-11) before the call runs.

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
  `policy_etag` and `expires_at`: the ask's own, from its tier rule's
  `ttl_seconds`, else 24 hours after it was raised (CORE-7). Raised in one
  of a person's further spaces, the ask still names the person
  (`started_by`), and its `summary` (so its title) begins with the space's
  name, `In <space>: …`, since `agent_action` has no field for it (CORE-10).
- **A further space records its asks with igni server**, so a decision
  wakes the space and not the person's desktop or default VM: DocChain's
  watch event names the ask and its person, never where it was raised.
  Between DocChain naming the document and igni writing its first
  version, so before anyone can decide on it, the publisher sends
  `PUT /v1/me/docchain-asks/{slug}` with the space's own session
  (`ask_spaces.py`, igni server's SRV-6). igni server not reachable, or
  not taking the session now (`401`, `5xx`), holds the ask back with the
  same backoff; an igni server that does not take it (`403`, `404`, a
  `409` for another space's) is logged and the ask goes on, so a decision
  wakes the person as before. Outside a further space nothing is sent.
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

### igni checks the phone's signature itself (CORE-11)

From the same tier, an approval read from DocChain runs the call only once
igni has checked the signature DocChain keeps with it
(`core/approvals/docchain/device_signatures.py`, called by
`DecisionIntake.read` after the verdict). DocChain refusing an unsigned
decision (DC-2) is not taken on trust. At least one `approve` entry of the
published version must pass all of these checks:

- It was made by a person the ask names to decide (`actor_kind: person`).
- Its `device_key_id` is one of that person's active phone keys. igni server
  lists them (`GET /v1/directory/people/{id}/device-keys`, SRV-2), read
  fresh for each check with the person's igni session token. A revoked
  phone's keys are not listed (SRV-8), and a non-member's answer (404) lists
  none. The quick key approves tier 1 only.
- Its ES256 signature (raw r‖s) is valid over `signed_payload`, which must
  be the RFC 8785 (JCS) form of an `igni.approval.v1` payload with exactly
  its fields.
- The payload names the signed-in organisation, the approver, the ask's
  DocChain slug, the version's hash, the ask's `action_digest` and `nonce`,
  `approve`, the entry's reason and its key.
- `signed_at` is within five minutes of the entry's `created_at`.

The version's hash is the chain's head (`GET …/chain`), which is what igni
mobile signs, since neither the decisions nor the version carry it; igni
acts only when the head is the version it published. A signature lifted
from another ask, version, document, organisation or decision fails.

If no entry passes, the ask keeps waiting and nothing runs. The reason is
logged and kept on the ask's row (`docchain_asks.refused`, migration
`c6f1d9a2b4e8`), and the next item or window attach reads it again. If igni
server can't be reached or won't list the keys (`DeviceKeysUnavailable`),
the inbox item is not handled, so it is retried, and a window attaching
settles nothing; the call never runs unchecked. An igni built with no key
reader refuses every approval at that tier. Rejections, withdrawals and
expiry are taken as before, since they run nothing. Below the tier, and with
none, no keys are read and nothing changes.

## An ask expires (CORE-7)

Every ask carries `expires_at` from when it is raised (`sandbox-approvals.md`,
"When an ask expires"), and the published ask carries the same: its field, and
the binding the approval commits to. Once it passes, the backend's expiry loop
(`backend/ask_expiry.py`) declines the ask, and first settles its
`docchain_asks` row `expired`, in the conditional update a decision takes
(`DocChainApprovals.expired`): a decision read at the same moment either settled
it first or is never acted on, and a later approval in DocChain reads "settled
before". An ask that expired before DocChain had it is not published at all.
The intake still declines an approval recorded after `expires_at` on its own.

**DocChain keeps the ask pending.** igni cannot withdraw it there: DocChain's
`POST …/versions/{n}/withdraw` is an approver's taking back an approval they
gave, refused on a version that is not approved ("Only an approved version can
be withdrawn") and to the version's writer, which igni is. The type's
`expires_at` is kept and not acted on. So an expired ask stays in the
approvers' lists, and its withdrawal is not in the ledger; see "Gaps".

## A run nobody here can answer waits for the phone (CORE-8)

A run with nobody to ask refused every ask at once: a scheduled run in Auto
with no window open, whose call the Bypass guard stops, and any session under
an unattended approvals policy (`sandbox`, `rules`) nobody is connected to,
whose call its own stricter mode asks about. With the pack's
`approvals.remote` on (`true`; anything else is off), such an ask waits for
a phone instead, when one of those who decide it has one:

- Who decides is who the published ask names: the pack's
  `approvals.approvers` when it names any, else the person whose run asked
  (see "Who decides"). With approvers named, the person's own phone is not
  looked for: they do not decide.
- "Has a phone": igni server lists an active device key of one of them
  (`IgniServerDeviceKeys`, the CORE-11 read), read one after another until
  one is found. None listed is no phone. Whoever igni server cannot say
  about (not signed in, unreachable, any answer but 200 or 404, a malformed
  key set) is taken to have none, and when nobody has one the ask is
  refused: a run never waits on a phone that may not exist.
- It also needs `docchain_project`, a signed-in person, and this process's
  DocChain approvals (`backend/docchain_approvals.py`, which provides
  `core/approvals/remote.py`'s `RemoteApproval`). A headless `igni -m` has
  none, so it refuses as before.
- The main agent's pause is registered as every ask is, and so published.
  A single call the Bypass guard, the permission pipeline or a group hook
  puts to the person is pushed as on a window, published to DocChain with
  the guard's reason as its summary, and waited on until the decision or the
  ask's `expires_at` (CORE-7): the policy's `guard_wait_seconds`, and nobody
  being connected, do not end that wait.
- The decision is read back as any DocChain decision is (CORE-4). For the main
  agent, the paused run is continued; for a call a live run waits on, the
  answer is given where it waits (`HitlController.answer_in_run`), checked
  against the call as raised, and the run goes on itself. A scheduled run
  shows as waiting meanwhile, and still gives up after its approval wait.
- A call put to the phone that ends unanswered (it expired, or its run was
  stopped) is settled `expired`, so a later decision runs nothing.

Off, or no phone: the refusal as before, with the same note to the model.
A sub-agent's own pause in such a session still ends its run (its asks are
not published), and a headless run refuses; see "Gaps".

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

- Reading phone keys (CORE-11): igni server answers a person's own session
  for their own keys and their group's named approvers', and a 404 for
  anyone else (igni server's
  `feat/a-persons-igni-reads-its-approvers-phone-keys`, with SRV-14). An
  app's or a space's VM is refused (401), which igni takes as igni server
  being unavailable, so an app's or a space's ask at the signing tier never
  runs.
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
- An expired ask is not withdrawn in DocChain (CORE-7): there is no call by
  which the writer of a pending version retracts it, and DocChain does not act
  on `expires_at`. Either would do: a writer's (or an agent's) `withdraw` of a
  pending version, recorded in the ledger and taking it out of the approvers'
  lists, which igni would call from `DocChainApprovals.expired`; or DocChain
  treating a pending `agent_action` past its `expires_at` as `expired`.
- Waiting for the phone (CORE-8) reads the phone keys of the person whose run
  asked, even when the pack names other `approvers`, who are the ones who
  decide. A sub-agent's own pause in an unattended session, and a headless
  `igni -m` run (no DocChain intake to resume it), still refuse at once.
- igni server's pack schema (SRV-14) carries tier rules as `{match, tier}`:
  `ttl_seconds` on a rule (CORE-7) and `approvals.remote` (CORE-8) are read
  here but not yet signed into a pack there.
