# Unreleased

What is merged on main since the last release. At the release it moves into `docs/releases/v<version>.md`.

### An app's sandbox approvals policy takes effect on a fresh VM and follows the organisation's limits

- **The policy and the limits in effect are those of the latest pack that verifies**, read when a session starts, when
  a workflow run asks for its own policy, and after every pack check (a 304 included). igni in a fresh app VM loaded
  its settings before the VM's token existed, so the pack was ignored ("nobody is signed in") and every session asked
  until igni was restarted; the token lives in tmpfs, so this was every cold boot. Now the next session after the
  token comes starts in the pack's mode, without a restart.
- **A settings load that never read the pack no longer clears the VM's policy.** Every load overwrote it, the first
  pass of each load and an MCP approval included, so a call decided by the app's policy was audited without its
  `approvals: sandbox, app <id>`, a guard stop under the app's policy alone could wait for ever instead of the
  policy's five minutes, and a run's `approvals="sandbox"` was refused as looser than `ask` while sessions ran in Auto.
- **A refreshed pack reaches a running igni**: a changed policy reaches new sessions and runs, and the organisation's
  limits (`allow_bypass: false`, the mode floor) clamp new sessions, a run's own policy, mode switches and every tool
  call of the sessions already running.
- A pack that does not verify, or cannot be read, is no policy: the VM asks.
