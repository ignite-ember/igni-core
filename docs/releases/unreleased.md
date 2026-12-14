# Unreleased

What is merged on main since the last release. At the release it moves into `docs/releases/v<version>.md`.

1.0.28 is the latest release ([v1.0.28.md](v1.0.28.md)).

## Extensions

- **An extension can ask the model in use for text** (`host.models.complete`, host schema 1.15.0).
  One prompt in, the whole answer back, with no tools, no session, no history and none of igni's
  own instructions, so the model can only write. Each piece is also sent while it is written, as
  `models.completion_delta`, to the extension that asked and nobody else. It needs the new
  `models.complete` permission. Artifacts uses it to rewrite an out-of-date document: before,
  that went to a full agent turn in a session of its own, which could stop on a permission
  request nobody saw and fail after ten minutes.
