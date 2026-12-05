# MCP Integration

igni uses the [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) as a **client** to connect to external MCP servers. This lets you extend igni with additional capabilities — browser automation, database access, custom APIs, and more — without writing plugins.

## How It Works

igni connects to external MCP servers at session start and makes their tools available to agents. This uses Agno's built-in `MCPTools` class.

To add an MCP server, create or edit `.mcp.json` in your project root (see below).

> **Note:** Both **stdio** and **SSE** transports are supported. Set `"type": "sse"` with a `"url"` field for SSE servers.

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
- **Connection isolation** -- each MCP server runs in its own process

## Tracing

While igni exports to your OpenTelemetry collector ([Configuration](CONFIGURATION.md#opentelemetry)), each tool call igni sends to an MCP server carries the run's W3C trace context in its `_meta` (`traceparent`, and `tracestate` when there is one). A server that traces can continue it, so its spans join the turn's trace. With nothing exported no trace context is sent.

## Best Practices

- **Commit `.mcp.json`** to version control so the team shares the same integrations
- **Use `.igni/.mcp.json`** for machine-specific servers (it is gitignored)
- **Restrict MCP servers per agent** using the `mcp_servers` frontmatter field -- don't give every agent access to every server
- **Prefer stdio** for local tools -- it requires no network configuration and is fully supported today

