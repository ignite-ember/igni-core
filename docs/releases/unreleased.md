# Unreleased

What is merged on main since the last release. At the release it moves into `docs/releases/v<version>.md`.

## A long chat no longer makes each turn read the whole chat again

- **Writing the usage ledger and reading the session's name read only the session's row.** Each model call records its tokens in the session's data, and each turn reads the session's name; both read the session through Agno, which brings back every run the chat has stored, each with the whole prompt it was asked with. In a 100-turn chat that was about 5.7 MB per read, so a plain turn read about 17 MB from the database, and a turn with tool calls more. On a cloud VM, where the session lives in the organisation's PostgreSQL, the guest received 2.8 GiB in 30 minutes of a long chat. Both now read the row alone: replayed for 100 turns against PostgreSQL, the bytes the database sends drop from 959 MB to 288 MB, and a turn at 100 turns from 17.2 MB to 5.7 MB, the one read Agno makes to build the history the model is shown. Nothing the model reads changes, and every stored run stays.
