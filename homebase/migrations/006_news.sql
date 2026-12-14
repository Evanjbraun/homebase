-- News: new posts from applied-AI labs and blogs, filtered against your interests.
-- Only the link, title, date and source are kept. A short summary is held while a post
-- waits for the AI filter, then cleared. Posts the filter drops keep only their link, so
-- they are never fetched or judged twice.
CREATE TABLE news_items (
  id           INTEGER PRIMARY KEY,
  url          TEXT NOT NULL UNIQUE,
  source       TEXT NOT NULL,
  title        TEXT,
  snippet      TEXT,
  published_at TEXT,
  found_at     TEXT NOT NULL,
  status       TEXT NOT NULL CHECK (status IN ('pending', 'kept', 'dropped')),
  topic        TEXT,
  attempts     INTEGER NOT NULL DEFAULT 0,
  judged_at    TEXT,
  opened_at    TEXT
);
CREATE INDEX news_items_status_published ON news_items (status, published_at DESC);

-- Per-source health, shown on the News card.
CREATE TABLE news_sources (
  name            TEXT PRIMARY KEY,
  last_checked_at TEXT,
  last_ok_at      TEXT,
  error           TEXT
);
