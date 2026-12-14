-- Per-transcript parser state (e.g. Codex cumulative totals) for incremental ingestion.
ALTER TABLE transcript_offsets ADD COLUMN state TEXT NOT NULL DEFAULT '{}';
-- Budget alerts fire once per threshold per period window (e.g. "day:2026-12-07").
ALTER TABLE budget_alerts ADD COLUMN period_key TEXT NOT NULL DEFAULT '';
CREATE UNIQUE INDEX budget_alerts_once ON budget_alerts (scope, period_key, threshold_pct);
CREATE INDEX usage_events_session ON usage_events (agent_session_id);
CREATE INDEX usage_events_origin_at ON usage_events (origin, at);
