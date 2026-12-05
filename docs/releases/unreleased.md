# Unreleased

What is merged on main since the last release. At the release it moves into `docs/releases/v<version>.md`.

## Claude reads the conversation from its prompt cache

- **Each step of a turn reads the conversation so far from the cache.** igni marked only the system prompt and the tool list with `cache_control`, so the conversation — most of a coding turn's prompt, growing by a tool call and its result every step — was sent at full price on every request. An `anthropic` model now also marks the conversation: its last block, where each request writes it, and the block the request before ended on, where it reads it back. In a five-turn coding session replayed against Anthropic's documented caching rules, the share of the prompt read from the cache goes from 47% to 88%, and the input cost from 59% to 24% of sending it uncached. Sub-agents, teams and workflows build their models the same way and get the same. Nothing the model reads changes: `cache_control` is read by the API.
- **`prompt_cache_ttl: 1h`** keeps a cached prompt for an hour instead of five minutes, for replies that come further apart; it costs twice as much to write. A cloud model takes the TTL igni server names for it. Every breakpoint takes the same TTL: Agno marks the tool list for five minutes whatever the system prompt's TTL, and a 5-minute breakpoint ahead of an hour's is a request Anthropic refuses.
- `prompt_caching: false` still turns all of it off.
