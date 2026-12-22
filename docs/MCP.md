# MCP Integration

igni uses the [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) as a **client** to connect to external MCP servers. This lets you extend igni with additional capabilities — browser automation, database access, custom APIs, and more — without writing plugins.

## How It Works

igni connects to external MCP servers at session start and makes their tools available to agents. This uses Agno's built-in `MCPTools` class.

To add an MCP server, create or edit `.mcp.json` in your project root (see below).

> **Note:** Three transports are supported: **stdio** (a local process), **streamable HTTP** (`"type": "http"`; `"streamable-http"` and `"streamableHttp"` are read the same) and **SSE** (`"type": "sse"`). The two HTTP ones take a `"url"` and optional `"headers"`.

## Configuration (.mcp.json)

Project-level MCP configuration lives in `.mcp.json` at the project root. This file can be committed to version control so the whole team shares the same tool integrations.

```json
{
  "mcpServers": {
    "playwright": {
      "command": "npx",
      "args": ["@playwright/mcp@latest"],
      "env": {}
    }
  }
}
```

### HTTP servers and their headers

```json
{
  "mcpServers": {
    "isora": {
      "type": "http",
      "url": "https://mcp.example.com/mcp",
      "headers": {
        "Authorization": "Bearer ${secret:ISORA_TOKEN}",
        "X-Tenant": "${env:TENANT_ID}"
      }
    }
  }
}
```

- A header value may name a secret the organisation gives this VM (`${secret:NAME}`) or a variable of igni's environment (`${env:NAME}`). They are filled in when the server connects and never written back. A server whose headers name something igni does not hold does not connect, and the reason names the placeholder, never a value.
- **Per-session headers.** An app embedding igni can send a server headers for one session only, for example the signed-in person's own token: the `set_mcp_session_headers` RPC (`host.mcp.set_session_headers` in the host object model). They go on top of the configured ones and win over them, are held in that session's memory only, and a connected server is reconnected with them at once. `{}` drops them.
- Header values, configured or per session, are masked as `[header:<server>/<name>]` wherever a tool's output would show them, as the shell's secrets are.
- An air-gapped install checks an HTTP server's URL against the network policy, as it does an SSE one's.
- For the person's own token, use per-session headers: the app's back end sets `Authorization` for the session, and it wins over everything configured.

### OAuth: the client-credentials grant

A server that wants a token from an authorization server, issued to igni itself (a service account, not a person), takes `oauth`:

```json
{
  "mcpServers": {
    "isora": {
      "type": "http",
      "url": "https://mcp.example.com/mcp",
      "oauth": {
        "token_url": "https://login.example.com/oauth/token",
        "client_id": "igni-app",
        "client_secret": "${secret:ISORA_CLIENT_SECRET}",
        "scopes": ["mcp.read", "mcp.write"],
        "audience": "https://mcp.example.com"
      }
    }
  }
}
```

- igni asks `token_url` with the OAuth 2.0 client-credentials grant (`client_secret_post`: the id and secret in the form; `scope` and `audience` only when given) and sends `Authorization: Bearer <token>` on every request, SSE or streamable HTTP.
- `client_id` and `client_secret` may name a secret or a variable as headers may; one igni does not hold refuses the connect and names the placeholder.
- The token is kept until a minute before it expires (an hour when the server does not say), then fetched again. A `401` from the server fetches a new token and sends the request once more.
- A token endpoint that gives no token refuses the connect, saying what it answered (its status, never its body).
- A session that sends its own `Authorization` header (the person's token) is not given the grant's: no token is fetched for it.
- The client secret and the token are masked as `[oauth:<server>/client_secret]` and `[oauth:<server>/token]` in every tool output, and never logged. An air-gapped install checks `token_url` against the network policy too.
- The authorization-code grant (a person signing in through a browser) is not supported: a person's token comes from the app, as a per-session header.

### Config Scopes

Configurations are loaded in order -- later files override earlier ones.

| Scope | Location | Shared? |
|---|---|---|
| **User** | `~/.igni/.mcp.json` | No, all projects |
| **Project** | `.mcp.json` (project root) | Yes, via git |
| **Local** | `.igni/.mcp.json` | No (gitignored) |

## Per-Agent MCP Filtering

Control which MCP servers are available to which agents using the `mcp_servers` field in the agent's `.md` file. This keeps all agent configuration in one place.

```markdown
# .igni/agents/database.md
---
name: database
description: Database operations and migrations
tools: Read, Write, Grep, Glob
mcp_servers: [postgres]
---
```

```markdown
# .igni/agents/editor.md
---
name: editor
description: Creates and modifies code files
tools: Read, Write, Edit, Bash, Glob, Grep
mcp_servers: [playwright, filesystem]
---
```

If `mcp_servers` is omitted or empty, the agent receives **all** connected MCP tools (backward-compatible default). Specifying `mcp_servers` restricts the agent to only those servers, and `mcp_servers: none` gives it no MCP server at all, so no MCP tool schemas are sent on its model calls.

See [Agents](AGENTS.md) for the full frontmatter reference.

## Managing Servers (`/mcp`)

Use the `/mcp` command in the client to open the MCP management panel. The panel shows all configured servers with their connection status, transport type, and available tools.

**Features:**
- **Browse** — see all servers from your `.mcp.json` files at a glance
- **Toggle** — connect or disconnect individual servers mid-session
- **Inspect** — expand a server and see its tool list
- **Policy awareness** — servers blocked by admin policy show a lock icon

After toggling a server, agents are automatically rebuilt with the updated tool set.

```
MCP Servers  2 connected / 3 total
  ● playwright     stdio   5 tools
  ● postgres       stdio   3 tools
  ○ custom-api     sse     disconnected
```

## Security

- **Tool filtering** -- the `mcp_servers` frontmatter field limits which agents can use which MCP tools
- **Connection isolation** -- each stdio MCP server runs in its own process; every connection, whatever its transport, is opened and closed by a task of its own, so a disconnect always closes it

## Tracing

While igni exports to your OpenTelemetry collector ([Configuration](CONFIGURATION.md#opentelemetry)), each tool call igni sends to an MCP server carries the run's W3C trace context in its `_meta` (`traceparent`, and `tracestate` when there is one). A server that traces can continue it, so its spans join the turn's trace. With nothing exported no trace context is sent.

## Best Practices

- **Commit `.mcp.json`** to version control so the team shares the same integrations
- **Use `.igni/.mcp.json`** for machine-specific servers (it is gitignored)
- **Restrict MCP servers per agent** using the `mcp_servers` frontmatter field -- don't give every agent access to every server
- **Prefer stdio** for local tools -- it requires no network configuration
- **Use streamable HTTP** for a remote server; SSE is the older transport

