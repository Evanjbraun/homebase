-- How many items a collector source's first read (24 hours back) and latest read found.
-- A first read that finds almost nothing gets a warning: the source may read too little.

ALTER TABLE connectors ADD COLUMN first_found INTEGER;
ALTER TABLE connectors ADD COLUMN last_found INTEGER;
