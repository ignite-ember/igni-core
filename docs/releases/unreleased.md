# Unreleased

What is merged on main since the last release. At the release it moves into `docs/releases/v<version>.md`.

## igni's token metric counts the prompt cache

- **`igni.llm.tokens` has `cache_read` and `cache_write` directions** beside `input` and `output`, from the cache figures the provider reports for each model call, so a dashboard can show how much of igni's prompts the cache served. Each figure is the provider's own: Anthropic's `input` leaves the cached tokens out, an OpenAI-compatible or Gemini provider's `input` includes its cache reads. See [OpenTelemetry](../CONFIGURATION.md#opentelemetry).

## Claude reads the conversation from its prompt cache

- **Each step of a turn reads the conversation so far from the cache.** igni marked only the system prompt and the tool list with `cache_control`, so the conversation — most of a coding turn's prompt, growing by a tool call and its result every step — was sent at full price on every request. An `anthropic` model now also marks the conversation: its last block, where each request writes it, and the block the request before ended on, where it reads it back. In a five-turn coding session replayed against Anthropic's documented caching rules, the share of the prompt read from the cache goes from 47% to 88%, and the input cost from 59% to 24% of sending it uncached. Sub-agents, teams and workflows build their models the same way and get the same. Nothing the model reads changes: `cache_control` is read by the API.
- **`prompt_cache_ttl: 1h`** keeps a cached prompt for an hour instead of five minutes, for replies that come further apart; it costs twice as much to write. A cloud model takes the TTL igni server names for it. Every breakpoint takes the same TTL: Agno marks the tool list for five minutes whatever the system prompt's TTL, and a 5-minute breakpoint ahead of an hour's is a request Anthropic refuses.
- `prompt_caching: false` still turns all of it off.
- **A sub-agent names its MCP servers in the same order every time.** Its instructions said "You have MCP tools from: …" in the order the servers happened to connect, so the same sub-agent with two servers sent a different system prompt after a reconnect or a restart, and nothing after it was read from the cache. The servers are now named, and attached, by name; the sentence is otherwise unchanged. Tests build the main agent in two sessions and two turns, a sub-agent twice with its servers connected in either order, and reconnect a server, and compare the tools and system prompt sent byte for byte; the main agent's were already stable.
- **`tools/measure_prompt_cache.py`** replays the coding session against a real Claude endpoint (Anthropic's API, or Claude in Foundry) in both modes and prints each request's cache reads and writes, each mode's share read from the cache and its input cost; the key is read from an environment variable and never printed.
