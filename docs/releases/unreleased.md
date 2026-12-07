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

## For integrators

- **Wire and RPC contract:** `run_error` carries `code` (`pii_detected`, `prompt_injection`, `input_not_allowed`; empty for every other failure) and, for `pii_detected`, `findings`: `{kind, where, start, end, line, column}` per finding, never the value. Both additive; a client that ignores them sees what it saw before. See [PII refusals](../CONFIGURATION.md#pii-refusals).
- **Host schema and storage:** unchanged.
