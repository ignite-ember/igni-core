# Unreleased

What is merged on main since the last release. At the release it moves into `docs/releases/v<version>.md`.

1.0.21 is the latest release ([v1.0.21.md](v1.0.21.md)).

## Workflows

- A workflow `agent()` call the provider refuses now fails with the provider's own reason. The run came back from
  Agno as an error and the bridge read the error text as the answer: a `schema` call reported "the answer is not
  JSON: Expecting value", and a call without `schema` returned the error text as if the agent had answered it
  (customer report D-B3). A refused schema now reads `schema refused by the provider: <reason>`, anything else
  `agent call failed: <reason>`.
- A `schema` with an object that lacks `"additionalProperties": false` is refused before a Claude connection is
  called, naming each such object by its JSON Pointer. The schema is not rewritten to add it: that would change
  what the model is asked for and may answer. OpenAI-style connections are unchanged. See `docs/HOOKS.md`.
