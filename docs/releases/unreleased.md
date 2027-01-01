# Unreleased

What is merged on main since the last release. At the release it moves into `docs/releases/v<version>.md`.

The latest release is 1.0.32 ([v1.0.32.md](v1.0.32.md)).

## Fixed

- **Python extensions start in a cloud VM again.** Since 1.0.30 none could: igni made their environment as the VM's
  unprivileged user, who may not write igni's extension store ("Permission denied"). igni makes the environment of a
  distributed extension itself, from its verified wheels. A development install is still built as that user, never as
  root.
- **A group's rules hold in a session that started before its pack arrived.** In a fresh cloud VM the pack's allow, ask
  and deny rules, limits, safety lists and hooks reached no open session until igni restarted. They now do at once, and
  a rule the pack drops goes.
- **A group's deny and ask rules are added to a person's own.** They replaced them before, at every start.
- **Answering whether a folder is trusted keeps the command line's flags**, such as `--no-web`.
