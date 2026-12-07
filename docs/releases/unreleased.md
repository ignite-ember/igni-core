# Unreleased

What is merged on main since the last release. At the release it moves into `docs/releases/v<version>.md`.

## What changed

### A turn reads only the runs that changed since the last turn

- **A chat's runs are kept between turns in the cloud.** At the start of every turn Agno reads every run of the chat to build the history the model is shown; at turn 100 that was 0.57 MB from the organisation's PostgreSQL, every turn, and more as the chat grew. The rows are now kept in the backend's memory with each row's version (PostgreSQL's `xmin`). Each later read fetches the chat's list of run ids and versions (about 57 bytes a run) and then only the runs that are new or changed. Every write to a run, by this backend or by anything else — another process on the same chat, an erasure, an admin's SQL — changes its version, and a deleted run drops out of the list, so nothing written elsewhere is missed. The rows handed to Agno are exactly the ones its own read returns, in the same order, so the model is shown byte-identical requests: a test plays the same chat with and without the cache, over a tool call, a sub-agent, an approval continued by a restarted backend (with the cache kept and with it empty), a compaction and a turn after it, and every request is the same.
- Replayed for 100 turns against PostgreSQL, with the app's `list_sessions` and `count_context_tokens` after every run: the database sends 6.1 MB instead of 30.5 MB. At turn 100 a turn reads 67 KB instead of 560 KB, and `get_chat_history` 24 KB instead of 522 KB.
- **Memory:** one cache per process, holding the 16 chats read most recently and at most 64 MiB of run text; a chat larger than that is read whole each time, as before. A deleted chat is dropped from it. The desktop's SQLite is read as before: it has no network to save, and its file can be written by another igni process.
- **Writing a session's row reads none of its runs.** The usage ledger's merge read the stored row with one run; it reads the row alone now.

### A PII refusal says what it found and where

- **A PII refusal says what it found and where, and lets example names pass.** A message refused by `guardrails.pii_detection` said only "Potential PII detected in input", also for a seed script's test account at a reserved domain. It now names each kind and place ("an email address on line 4, columns 9–30"), never the value; addresses at `example`, `example.com/.net/.org`, `.test`, `.invalid`, `.localhost` (RFC 2606, RFC 6761) and the fictional 555-01XX numbers pass. The refusal still never reaches the model.

### A cancelled run's approvals are withdrawn everywhere, and a late answer is told apart

- **A cancel tells every window its approvals are gone.** Cancelling a run dropped its waiting approvals but said nothing: a window, or a program, kept its dialog open. Each now gets a `requirement_resolved`, as a new message already sent.
- **A question a spawn or a safety check still waits on is refused at the cancel.** It used to stay open until its asker unwound; a run started meanwhile (a `user_message` with `force`, seconds after the cancel) relayed it in its own stream as its own approval, and answering it once the asker was gone said "Unknown requirement" (customer report B2). It is now refused when the cancel comes: shown to nobody again, relayed by no later run, and an answer to it changes nothing.
- **A cancel stops the run before it refuses the question the run waits on.** Refused first, the question woke the call waiting on it, and while the windows were being told the run could go on past the refused call and end on its own, without "Run cancelled". The run's tasks are now cancelled first.
- **An answer to an approval no longer waiting is refused with a code.** The `error` saying "Unknown requirement: …" now carries `code: "unknown_requirement"` (a new field on `error`, empty for every other error), so a client tells a late answer — its run cancelled or ended, or another client answered first — from a refusal of the answer itself. igni-client yields it as an `ApprovalWithdrawn` and follows the run on.

### A model switch made before the model list arrived says so

- **`switch_model` fails with `not_ready` when igni server's model list has not come.** On a cloud VM the models come with the VM's sign-in, which after a restart can take longer than the switch's 15 s wait (a sign-in igni server did not answer is retried after 5, 15, 30 and 60 s). The switch then said "Unknown model: '…'. Available:" with an empty list (customer report B5). It now fails with the new RPC code `not_ready` and "the model list has not arrived from igni server yet; try again shortly", nothing switched; igni-client asks again by itself for up to a minute. The `model_switch` message answers the same words. A model the list does not hold is still refused as unknown.

## For integrators

- **Wire and RPC contract:** `run_error` carries `code` (`pii_detected`, `prompt_injection`, `input_not_allowed`; empty for every other failure) and, for `pii_detected`, `findings`: `{kind, where, start, end, line, column}` per finding, never the value. Both additive; a client that ignores them sees what it saw before. See [PII refusals](../CONFIGURATION.md#pii-refusals).
- **Wire:** `error` has a new field, `code` (`unknown_requirement`, or empty). `requirement_resolved` is also sent for approvals a cancel withdraws.
- **RPC:** a new error code, `not_ready`: nothing changed, the same call made again shortly works.
- **Host schema and storage:** unchanged.
- **Model contract:** unchanged. Every new text is for clients and the person; nothing the model is shown changes.
