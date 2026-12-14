-- Full v1 schema (spec section 13). Later milestones fill these tables; defining
-- them up front keeps migrations additive.

CREATE TABLE settings (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL            -- JSON
);

CREATE TABLE connectors (
  id           TEXT PRIMARY KEY,
  enabled      INTEGER NOT NULL DEFAULT 1,
  config       TEXT NOT NULL DEFAULT '{}',
  health       TEXT NOT NULL DEFAULT 'unknown',
  health_msg   TEXT,
  last_sync_at TEXT,
  cursor       TEXT
);

CREATE TABLE items (
  id           INTEGER PRIMARY KEY,
  source       TEXT NOT NULL,
  kind         TEXT NOT NULL,
  external_id  TEXT NOT NULL,
  thread_id    TEXT,
  author       TEXT,
  title        TEXT,
  body         TEXT,
  url          TEXT,
  received_at  TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  raw          TEXT,
  created_at   TEXT NOT NULL,
  updated_at   TEXT NOT NULL,
  UNIQUE (source, external_id)
);
CREATE INDEX items_kind_received ON items (kind, received_at DESC);

CREATE TABLE item_state (
  item_id       INTEGER PRIMARY KEY REFERENCES items (id) ON DELETE CASCADE,
  done_at       TEXT,
  snoozed_until TEXT,
  pinned        INTEGER NOT NULL DEFAULT 0,
  read_at       TEXT
);

CREATE TABLE annotations (
  item_id     INTEGER PRIMARY KEY REFERENCES items (id) ON DELETE CASCADE,
  item_hash   TEXT NOT NULL,
  priority    TEXT,
  needs_reply INTEGER,
  category    TEXT,
  summary     TEXT,
  reason      TEXT,
  provider    TEXT,
  model       TEXT,
  created_at  TEXT NOT NULL
);

CREATE TABLE tasks (
  id         INTEGER PRIMARY KEY,
  title      TEXT NOT NULL,
  status     TEXT NOT NULL CHECK (status IN ('suggested', 'open', 'done', 'dismissed')),
  due        TEXT,
  item_id    INTEGER REFERENCES items (id) ON DELETE SET NULL,
  origin     TEXT NOT NULL CHECK (origin IN ('ai', 'user')),
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE digests (
  id         INTEGER PRIMARY KEY,
  created_at TEXT NOT NULL,
  body_md    TEXT NOT NULL,
  item_ids   TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE jobs (
  id            TEXT PRIMARY KEY,
  name          TEXT NOT NULL,
  kind          TEXT NOT NULL,
  schedule      TEXT,
  enabled       INTEGER NOT NULL DEFAULT 1,
  provider      TEXT,
  model         TEXT,
  last_run_at   TEXT,
  next_run_at   TEXT
);

CREATE TABLE job_runs (
  id          INTEGER PRIMARY KEY,
  job_id      TEXT NOT NULL REFERENCES jobs (id) ON DELETE CASCADE,
  started_at  TEXT NOT NULL,
  finished_at TEXT,
  status      TEXT NOT NULL,
  items_in    INTEGER,
  items_out   INTEGER,
  provider    TEXT,
  model       TEXT,
  usage       TEXT,
  error       TEXT
);

CREATE TABLE agent_sessions (
  id               TEXT PRIMARY KEY,
  provider         TEXT NOT NULL,
  tier             TEXT NOT NULL CHECK (tier IN ('detected', 'managed')),
  pid              INTEGER,
  cmdline          TEXT,
  cwd              TEXT,
  session_ref      TEXT,
  status           TEXT,
  title            TEXT,
  started_at       TEXT,
  last_activity_at TEXT,
  ended_at         TEXT
);

CREATE TABLE audit (
  id     INTEGER PRIMARY KEY,
  at     TEXT NOT NULL,
  actor  TEXT NOT NULL CHECK (actor IN ('user', 'job')),
  action TEXT NOT NULL,
  target TEXT,
  detail TEXT
);

CREATE TABLE usage_events (
  id                 INTEGER PRIMARY KEY,
  at                 TEXT NOT NULL,
  origin             TEXT NOT NULL CHECK (origin IN ('homebase', 'agent_session')),
  job_run_id         INTEGER REFERENCES job_runs (id) ON DELETE SET NULL,
  agent_session_id   TEXT,
  feature            TEXT NOT NULL,
  provider           TEXT NOT NULL,
  model              TEXT,
  input_tokens       INTEGER NOT NULL DEFAULT 0,
  output_tokens      INTEGER NOT NULL DEFAULT 0,
  cache_write_tokens INTEGER NOT NULL DEFAULT 0,
  cache_read_tokens  INTEGER NOT NULL DEFAULT 0,
  reasoning_tokens   INTEGER,
  total_tokens       INTEGER NOT NULL DEFAULT 0,
  cost_usd           REAL,
  cost_source        TEXT NOT NULL CHECK (cost_source IN ('reported', 'computed', 'none')),
  estimated          INTEGER NOT NULL DEFAULT 0,
  duration_ms        INTEGER,
  project_path       TEXT,
  dedupe_key         TEXT UNIQUE
);
CREATE INDEX usage_events_at ON usage_events (at);

CREATE TABLE usage_daily (
  date               TEXT NOT NULL,
  origin             TEXT NOT NULL,
  feature            TEXT NOT NULL,
  provider           TEXT NOT NULL,
  model              TEXT NOT NULL DEFAULT '',
  project_path       TEXT NOT NULL DEFAULT '',
  runs               INTEGER NOT NULL DEFAULT 0,
  input_tokens       INTEGER NOT NULL DEFAULT 0,
  output_tokens      INTEGER NOT NULL DEFAULT 0,
  cache_write_tokens INTEGER NOT NULL DEFAULT 0,
  cache_read_tokens  INTEGER NOT NULL DEFAULT 0,
  total_tokens       INTEGER NOT NULL DEFAULT 0,
  cost_usd           REAL NOT NULL DEFAULT 0,
  estimated_tokens   INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (date, origin, feature, provider, model, project_path)
);

CREATE TABLE transcript_offsets (
  path        TEXT PRIMARY KEY,
  provider    TEXT NOT NULL,
  byte_offset INTEGER NOT NULL DEFAULT 0,
  size        INTEGER NOT NULL DEFAULT 0,
  mtime       REAL NOT NULL DEFAULT 0,
  session_ref TEXT
);

CREATE TABLE budget_alerts (
  id            INTEGER PRIMARY KEY,
  at            TEXT NOT NULL,
  scope         TEXT NOT NULL,
  period        TEXT NOT NULL,
  threshold_pct INTEGER NOT NULL,
  used          REAL NOT NULL,
  limit_value   REAL NOT NULL
);
