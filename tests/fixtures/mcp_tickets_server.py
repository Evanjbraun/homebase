"""Tiny stdio MCP server for tests: a fake ticket tracker (official mcp SDK, v2 API)."""

from mcp.server.mcpserver import MCPServer

server = MCPServer("fake-tickets")


@server.tool()
def search_issues(jql: str) -> list[dict]:
    """Open issues assigned to me."""
    assert "currentUser()" in jql
    return [
        {
            "key": "OPS-12",
            "self": "https://jira.example.com/browse/OPS-12",
            "fields": {
                "summary": "Rotate staging credentials",
                "updated": "2026-12-07T10:00:00Z",
                "reporter": {"displayName": "Sam R"},
                "description": "Due Friday.",
            },
        },
        {
            "key": "OPS-15",
            "self": "https://jira.example.com/browse/OPS-15",
            "fields": {
                "summary": "Upgrade ingress controller",
                "updated": "2026-12-06T09:00:00Z",
                "reporter": {"displayName": "Dana O"},
            },
        },
    ]


@server.tool()
def notes() -> str:
    """Plain-text output (not JSON)."""
    return "Quarterly planning starts Monday"


@server.tool()
def broken() -> str:
    raise RuntimeError("tracker is down")


if __name__ == "__main__":
    server.run("stdio")
