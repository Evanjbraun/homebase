-- Items that disappeared upstream (review request removed, PR merged, notification read
-- on GitHub) leave the screen without being marked done by the user. Cleared again if
-- the item reappears.
ALTER TABLE item_state ADD COLUMN resolved_at TEXT;
