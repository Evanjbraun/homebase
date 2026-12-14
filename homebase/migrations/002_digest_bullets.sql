-- Structured Brief bullets ({text, item_ids}) alongside the markdown body.
ALTER TABLE digests ADD COLUMN bullets TEXT NOT NULL DEFAULT '[]';
CREATE INDEX job_runs_job_started ON job_runs (job_id, started_at DESC);
