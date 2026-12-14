# Things worth doing, not yet done

Ideas that survived a conversation but not a schedule. Each entry says
what to build, and — more importantly — what evidence made it look
worth building, so a later reader can decide whether the reason still
holds.

---

## Temporary sessions for extensions (next release)

**What.** `host.sessions.create` takes a lifetime: an extension marks a
session it starts as temporary, kept 7, 14 or 30 days, and igni deletes
it after that. A session the person opens and writes in stops being
temporary — it is theirs now. The sessions list may show temporary ones
apart, or hide them; the person can still open, keep or delete any.

**Why.** The Artifacts extension runs each document's update in a
session of its own ("Artifacts · <document>"), so updates never share
context. That is right, but one fix of a chain leaves a dozen sessions in
the person's list, and an extension has no way to delete a session, so
they pile up for ever. Asked for by the owner on 2026-12-14, to ship with
the next release.

**Where it belongs.** igni-core: the `sessions.create` host call (a
`keep_days` argument), the session store (an expiry, and a sweep that
deletes expired sessions with their files), the manifest grant if
deleting needs one. igni-sdk: the host model and the Python/TypeScript
bridges, regenerated from the core's schema. igni-app: the sessions list.
Then the Artifacts extension passes it for its update sessions.

Since `host.models.complete` (PR #187), Artifacts writes its updates
without a session; it still opens sessions on an igni without that call,
and other extensions will open their own.

## Breadcrumbs an extension's page fills (next release)

**What.** igni's header shows where the person is inside an extension's
page, after the extension's own name: "Artifacts › Architecture ›
Refunds API: design". The page sets the trail through its bridge
(`setCrumbs([{label, location}])`); pressing a crumb hands its
`location` back to the page, as a restored location is handed back
today, and the page goes there. An empty trail shows the extension's
name alone. A crumb is a label and a location only: no icons, no
markup, a length cap, so a page cannot dress the header up as igni's
own.

**Why.** Artifacts draws its own "Artifacts / <document>" line inside
the page, under igni's header, which already says "Artifacts": the
same place said twice, and a strip of the page spent on it. Asked for
by the owner on 2026-12-14, to ship with the next release.

**Where it belongs.** igni-sdk: the page bridge (`setCrumbs`, and the
crumb pressed coming back as a location), with its message added to the
frame protocol. igni-app: the header draws the trail and sends the
pressed crumb's location to the frame. igni-core: nothing, unless the
trail should reach the host model for other extensions to read (not
needed for the first cut). Then Artifacts sends its trail and drops its
own crumb line.

---

## Run the group-config checks against a live server in CI

**What.** Wire `scripts/check_group_config.py` and
`scripts/check_group_session.py` into the release-readiness workflow,
against a throwaway igni__server stood up in the job: start Postgres and
the API, seed a Default group holding one entry of every kind, run both
scripts, tear it down. Both already exit non-zero on failure, so they
can gate a release as-is.

**Why.** These two scripts close the one class of bug that unit testing
here has never caught: **wiring between components**. Each subsystem's
loader has tests, and each of those tests passes by handing the loader a
directory. Nothing asserted that the session actually *hands it that
directory*. Twice now that gap has shipped a real fault:

- Group MCP servers never reached the session at all. `MCPClientManager`
  built its own loader and `apply_to_mcp` only merged plugin servers.
  Every MCP unit test passed. Booting a real `Session` found it in
  seconds.
- The ETag on `/me/group/pack` could never match, because it hashed
  `fetched_at` — which is `now()`. The revalidation tests passed; they
  compared the client's behaviour against a fixture, not against a
  server computing its own tag.

Both are invisible to a mock and obvious to a live boot. The scripts
exist because of them; running them by hand only helps on the days
somebody remembers to.

**Where it belongs.** `release-readiness.yml`, not `ci.yml`. Same
argument the existing onboarding smoke makes for itself: it needs real
infrastructure, takes minutes not seconds, and the thing it catches
drifts on its own schedule rather than per-PR. Nightly plus on-tag is
the right cadence.

**The awkward part.** The job needs both repos — igni for the
scripts, igni__server for the thing to point them at. Either check out
igni__server as a second path in the same job, or publish a server
container image the job can `docker run`. The image is cleaner and
matches how a customer actually gets the server; the two-checkout
version is faster to write. Start with the checkout, move to the image
if it gets fragile.

---

## Reshape where configuration lives

See **[CONFIG_LAYOUT_PLAN.md](CONFIG_LAYOUT_PLAN.md)** — four decisions
that turn out to be one change: rename `.igni` to `.igni`, stop the
server's pack landing in the project, let a project file of the same
name win, and move everything sensitive to `~/.igni`.

The plan's verification section is a stronger argument for the CI item
above than the one written there: the failures it describes are a loader
whose search order is right in a fixture and wrong in a real session, a
credential resolving from the wrong tier after the config split, and a
home-directory migration that by definition runs once on a machine that
already has data. None of those are reachable from unit tests.

---

## Seeing what an app does, without signing in as the app

**What.** An app (a producer an org admin registers, signing in only with
its own private key) runs on its own VM, and its spaces are usually its
own customers. Who sees what:

- **The app's owner sees content, through the SDK, as the app.**
  `igni-client` already reads back sessions, their turns, live events and
  the app's spaces. Add a small read-only command to the SDK — sign in
  with the app's key, list sessions, show one, follow one — so looking
  does not mean writing a script.
- **The org admin sees metadata in the portal, never content.** VM state,
  wake times and node; runs (count, duration, outcome, error class,
  tokens, model); tool calls by name and outcome, never arguments or
  results; pending approvals and who answered them; the licence band
  count; the audit trail. The data leaves the VM through an **allow-list
  of fields**, so text, files and tool arguments cannot reach the portal
  by accident. Write the list down: air-gapped customers will ask for it.
- **A person may answer an app's pending approval as themselves**, seeing
  only the pending call, recorded in the audit as that person. Today the
  app answers in its own code.

**Why not a login as the app in the desktop app.** It needs the app's
private key on a laptop, or a "person acts as app" path that breaks the
rule that an app acts only as itself. Whoever signed in would see every
conversation of the app and of all its spaces — exactly the sensitive
data — and the audit could no longer tell the developer from the
automated app.

**Where it belongs.** The command in `igni-client` (igni-sdk); the
allow-list where the gateway and the VM report (igni__cloudvm, igni-core
telemetry); the view in igni-server's portal. A section of the cloud
switch's design doc, `docs/design/local-cloud-switch.md`, which leaves it
out of scope (§14): the switch is built and merged, and only ever connects
as the person, never as an app.

---

## A browser-testing VM profile

**What.** A Fleet VM profile with Chromium and Playwright, a ceiling of
about 2 GiB and 2+ vCPUs (the `standard` profile's 256 MiB and one vCPU
cannot hold a browser), and the egress the tests need: `internet` for
public sites, or the customer's staging hosts on `network.allow`.

**Why.** Testing websites is the first thing people ask a cloud igni to
do, and everything it needs exists already: profile layers
(`image/profile/build_layer.sh` in igni__cloudvm, built from the
customer's own mirror) and per-profile egress (`crates/node-agent/src/net.rs`).
It wants only a tested profile and a measured memory ceiling.

---

## A recipe: igni drives a Windows machine elsewhere

**What.** Fleet VMs are Linux Firecracker microVMs: no Windows guest, no
display. To test a Windows desktop application, igni starts a Windows
machine through its provider's API (Azure, AWS, GCP, Hyper-V), runs the
tests remotely (WinAppDriver, SSH, RDP automation), fills the tables and
reports, stops the machine, and its own VM suspends. A written, tested
recipe for that, covering:

- a key that may start and stop that one machine, and nothing else;
- the provider's API, the machine, and the report's destination on the
  profile's `network.allow`;
- a backstop that does not depend on igni: provider-side auto-shutdown
  or a budget alert, so a crashed run cannot leave the machine billing;
- whether an active run keeps igni's VM from pausing
  (`idle_before_pause_s`) through a long suite where igni only polls —
  check this before promising it;
- approvals: starting machines costs money, so a person approves once,
  or the scheduled run carries a policy that allows only those calls.

**Why not Windows in Fleet.** A Windows node pool means full VMs
(QEMU/KVM), its own image, guest agent and licensing, and wakes in
seconds rather than milliseconds — a separate product. Wine covers only
simple programs.

---

## Fix the Bedrock and Vertex rows of the Claude Code comparison

`docs/CONFIGURATION.md` says AWS Bedrock and Google Vertex work as "a
BYOM registry entry with a Bedrock (Vertex) URL". They do not: both need
requests signed with the cloud's own credentials (SigV4, Google OAuth),
and igni signs nothing — the `anthropic` provider sends a key as
`X-Api-Key`. The answer is igni server as the proxy (the item below in
igni-server's plan): igni points `provider: anthropic` or `openai_like`
at igni server with `cloud_token`, and the server holds the cloud
credentials. Until that ships, the row should say "through a proxy that
signs the requests".
