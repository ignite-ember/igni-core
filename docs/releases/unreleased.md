# Unreleased

What is merged on main since the last release. At the release it moves into `docs/releases/v<version>.md`.

Since 1.0.24 ([v1.0.24.md](v1.0.24.md)):

- **A session the server evicts, closes or shuts down now closes its Agno database**, once its last save has finished; a long-running server no longer keeps one SQLite connection and worker thread per evicted session (I14).
