# Unreleased

What is merged on main since the last release. At the release it moves into `docs/releases/v<version>.md`.

## Since 1.0.25

1.0.25 is the latest release ([v1.0.25.md](v1.0.25.md)).

### Unchecked mode

A new permission mode, `unchecked`, runs every tool call with no check at
all: no approval prompt, no Bypass guard, no protected paths, no blocked
commands, no `safety.require_confirmation` list and no `deny` or `ask`
rules. `PreToolUse` hooks and the turn's limits still apply, and every call
is audited with `"mode": "unchecked"`.

- Closed by default. Under an organisation, the group's verified pack must
  carry `allow_unchecked: true` (an org admin's switch in igni server's
  portal), and a deployed managed-settings file must say
  `permissions.allow_unchecked: true`. A pack that is missing or does not
  verify allows nothing; `allow_bypass: false` or a mode floor closes it too.
  On a desktop with no igni server and no managed file the person may enter it.
- Entered only by the person: `/unchecked on` (the app's mode picker sends it).
  Never a starting mode, never from `--auto-approve`, a scheduled task, a
  workflow's `approvals` or the agent's `slash_command`; `/help` does not
  list it. Refused, the session stays where it was and the person is told
  why; revoked mid-session, the next call is decided in `default`.
- The wire's `PermissionModeName` gains `unchecked` (`docs/rpc-contract.json`).

See [CONFIGURATION.md](../CONFIGURATION.md#unchecked-mode-allow_unchecked).
