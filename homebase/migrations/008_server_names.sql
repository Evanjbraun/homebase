-- MCP servers are keyed by the name their tools use (claude_ai_Gmail), not the CLI's
-- display name (claude.ai Gmail). Earlier versions also saved the display name, so each
-- connected server showed twice. Those rows held a status but no tools; the next scan or
-- run records them again under the right name.

DELETE FROM mcp_servers WHERE name GLOB '*[^A-Za-z0-9_-]*';
