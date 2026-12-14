# Add a source in 5 minutes

Homebase can pull items from **any MCP server**: Jira, Linear, ServiceNow, Confluence, Gmail, an internal tool. You don't change Homebase's code. You point at a server, name a tool, and map its results to items. For blogs and status pages, use an **RSS/Atom feed**.

Both live in your data folder (`%APPDATA%\homebase` on Windows, `~/.homebase` elsewhere).

## 1. Register the MCP server (`mcp.json`)

This is the same shape Claude Desktop and Claude Code use, so you can usually copy an entry straight from their config:

```json
{
  "mcpServers": {
    "jira": {
      "command": "npx",
      "args": ["-y", "@example/jira-mcp"],
      "env": { "JIRA_URL": "https://acme.atlassian.net" }
    },
    "linear": { "url": "https://mcp.linear.app/mcp" }
  }
}
```

`command` + `args` (+ `env`) runs a local stdio server. `url` connects to a streamable-HTTP server.

> **Secrets:** prefer servers that read credentials from your OS keychain or their own login flow. Anything you put in `env` here is plain text in this file.

## 2. Describe the source (`config.toml`)

```toml
[[connectors.mcp]]
name = "jira"                     # becomes the item source and the connector "mcp:jira"
server = "jira"                   # key in mcp.json
tool = "search_issues"            # the tool to call on each sync
args = { jql = "assignee = currentUser() AND statusCategory != Done" }
kind = "ticket"                   # ticket | announcement | mention | email | ...
items_path = "issues"             # optional: where the list lives in the result
map = { external_id = "key", title = "fields.summary", url = "self",
        received_at = "fields.updated", author = "fields.reporter.displayName",
        body = "fields.description" }
complete = true                   # the tool returns ALL current items: missing ones auto-resolve
```

- `map` uses dot paths into each result record (`fields.summary`, `labels.0.name`). `external_id` and `title` are required, and records without them are skipped.
- Results are read from the tool's structured output when it has one, otherwise from its text parsed as JSON. Plain-text output becomes one item per text block.
- With `complete = true`, items that stop appearing (closed tickets) leave the screen on the next sync, and they come back if they reappear.

Homebase picks the change up within seconds. The source shows on **Connectors** (under Advanced) as `mcp:jira`, with honest health: unknown server, missing command, tool errors, and timeouts each show their exact message. Each source has its own **Send content to AI** toggle.

## 3. Need logic? Use a mapper

When a field map isn't enough (skip closed items, combine fields), write a mapper in `<data dir>/mappers/`:

```toml
[[connectors.mcp]]
name = "linear"
server = "linear"
tool = "list_issues"
args = { assignee = "me" }
mapper = "linear_issues"          # <data dir>/mappers/linear_issues.py
```

See [`docs/examples/mappers/linear_issues.py`](examples/mappers/linear_issues.py). A mapper is just `def map(record) -> dict | None`. Mappers are your own code, loaded only from your data folder.

## RSS / Atom feeds

```toml
[connectors.rss]
enabled = true

[[connectors.rss.feeds]]
name = "Company blog"
url = "https://blog.example.com/feed.xml"

[[connectors.rss.feeds]]
name = "Status"
url = "https://status.example.com/history.atom"
```

Entries go to **Company Announcements**. Feeds are capped at 2 MB and 30 items each. If one feed fails, the others still sync and the failure shows on the Connectors page.

## How sources are used

Sync never calls a model. Synced items then flow through the normal pipeline: Inbox, triage (if AI is allowed for that source), the Brief, and Action Items. MCP tools are only ever called by the connector during sync, never from inside a model call.
