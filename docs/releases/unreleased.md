# Unreleased

What is merged on main since the last release. At the release it moves into `docs/releases/v<version>.md`.

1.0.20 is the latest release ([v1.0.20.md](v1.0.20.md)).

## Fixed

- **A PII refusal says what it found and where, and lets example names pass.** A message refused by `guardrails.pii_detection` said only "Potential PII detected in input", also for a seed script's test account at a reserved domain. It now names each kind and place ("an email address on line 4, columns 9–30"), never the value; addresses at `example`, `example.com/.net/.org`, `.test`, `.invalid`, `.localhost` (RFC 2606, RFC 6761) and the fictional 555-01XX numbers pass. The refusal still never reaches the model.

## Protocol

- `run_error` carries `code` (`pii_detected`, `prompt_injection`, `input_not_allowed`; empty for every other failure) and, for `pii_detected`, `findings`: `{kind, where, start, end, line, column}` per finding, never the value. Both additive; a client that ignores them sees what it saw before. See [PII refusals](../CONFIGURATION.md#pii-refusals).

