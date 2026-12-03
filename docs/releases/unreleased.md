# Unreleased

What is merged on main since the last release. At the release it moves into `docs/releases/v<version>.md`.

## What changed

### The files panel follows the project

**A file or folder made anywhere shows within a second or two.** Before, `complete_files` listed the project once
per session and never again: a folder made in the terminal, a file an upload or another program wrote, or a deleted
file did not show until the chat's backend was rebuilt. The panel's own Refresh got the same stale list too. This
was the same locally and in a cloud workspace.

- igni stamps every folder the list shows with its modification time, which changes when an entry is added,
  removed or renamed in it. A `complete_files` call, and a look once a second while a window is connected, compare
  the stamps. git or the walk runs again only when a stamp moved. A look that is slow on a huge project is made less
  often.
- When the list changes, igni pushes the new `files_changed` channel to the chat's windows. The push names no path.
  A window fetches the list again.
- `complete_files` also returns `directories` for an empty query: the folders with no listed file in them. These
  are empty folders, or folders holding only ignored files. A folder made with `mkdir` shows before anything is
  put in it. An extension's grant cuts them like `matches`.
- A tracked file deleted from disk leaves the list. Before, `git ls-files --cached` kept listing it.
- The walk used for a folder that is not a git repository no longer goes into `node_modules`, `.venv` or the other
  skipped folders before throwing their files away.
