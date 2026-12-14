-- Agent collector state that outlives first-run setup.
-- mcp_servers: the MCP servers the claude CLI reached (claude.ai connectors and servers in
--   Homebase's mcp.json), with the tools it loaded, kept from scans and collect runs.
-- collector_sources: sources turned on from Setup or the Connectors page. Sources written
--   by hand in config.toml are read from there; these are the ones the UI owns.
-- Whether a source is on lives in the connectors table (id 'agent:<name>'), like any
-- other connector.

CREATE TABLE mcp_servers (
  name        TEXT PRIMARY KEY,
  status      TEXT NOT NULL DEFAULT 'unknown',
  origin      TEXT,
  tools       TEXT NOT NULL DEFAULT '[]',
  note        TEXT,
  stale       INTEGER NOT NULL DEFAULT 0,  -- mcp.json changed: look again on the next run
  seen_at     TEXT,
  updated_at  TEXT NOT NULL
);

CREATE TABLE collector_sources (
  name         TEXT PRIMARY KEY,
  servers      TEXT NOT NULL DEFAULT '[]',
  tools        TEXT NOT NULL DEFAULT '[]',
  kinds        TEXT NOT NULL DEFAULT '[]',
  time_window  TEXT NOT NULL DEFAULT 'new',
  look_for     TEXT NOT NULL,
  created_at   TEXT NOT NULL,
  updated_at   TEXT NOT NULL
);
