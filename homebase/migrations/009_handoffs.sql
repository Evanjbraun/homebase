-- Suggested next steps. An item's judgment (rule or triage) may name one handoff its
-- owner's coding agent could start: action. The user can dismiss the suggestion and keep
-- the item. A handoff is a managed agent session started from one, with the brief it
-- was given. repo_folders remembers where each repository is cloned on this computer.

ALTER TABLE annotations ADD COLUMN action TEXT;
ALTER TABLE item_state ADD COLUMN action_dismissed_at TEXT;

CREATE TABLE handoffs (
  id          INTEGER PRIMARY KEY,
  item_id     INTEGER REFERENCES items (id) ON DELETE SET NULL,
  action      TEXT NOT NULL,
  provider    TEXT NOT NULL,
  session_id  TEXT,
  cwd         TEXT NOT NULL,
  brief_path  TEXT NOT NULL,
  draft_path  TEXT,
  created_at  TEXT NOT NULL
);
CREATE INDEX handoffs_item ON handoffs (item_id, created_at DESC);

CREATE TABLE repo_folders (
  repo       TEXT PRIMARY KEY,  -- host/owner/name, lowercase
  path       TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
