-- On-demand AI results attached to an item: drafts, Q&A answers, meeting prep.
CREATE TABLE item_ai (
  id         INTEGER PRIMARY KEY,
  item_id    INTEGER NOT NULL REFERENCES items (id) ON DELETE CASCADE,
  kind       TEXT NOT NULL CHECK (kind IN ('draft', 'ask', 'prep')),
  question   TEXT,
  answer     TEXT NOT NULL,
  provider   TEXT,
  model      TEXT,
  created_at TEXT NOT NULL
);
CREATE INDEX item_ai_item ON item_ai (item_id, created_at DESC);
