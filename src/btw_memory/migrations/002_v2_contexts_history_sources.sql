-- Migration 002: logical context routing, external evidence URLs, and memory revision history
PRAGMA foreign_keys = ON;

ALTER TABLE sessions ADD COLUMN context_id TEXT NOT NULL DEFAULT '';
ALTER TABLE messages ADD COLUMN source_url TEXT NOT NULL DEFAULT '';
ALTER TABLE memories ADD COLUMN source_url TEXT;

CREATE TABLE IF NOT EXISTS memory_history (
  id INTEGER PRIMARY KEY,
  scope_id TEXT NOT NULL,
  key TEXT NOT NULL,
  rev INTEGER NOT NULL,
  value TEXT,
  status TEXT NOT NULL,
  source_id INTEGER REFERENCES messages(id) ON DELETE SET NULL,
  source_host TEXT,
  source_session TEXT,
  source_entry TEXT,
  source_url TEXT,
  updated_ms INTEGER NOT NULL,
  UNIQUE(scope_id, key, rev)
);

CREATE INDEX IF NOT EXISTS sess_proj_ctx ON sessions(project, visibility, context_id, chat_id, actor_id);
CREATE INDEX IF NOT EXISTS mem_hist_scope_key ON memory_history(scope_id, key, rev DESC);

-- Backfill existing v1 memories into memory_history cleanly
INSERT OR IGNORE INTO memory_history(
  scope_id, key, rev, value, status, source_id, source_host, source_session, source_entry, source_url, updated_ms
)
SELECT
  scope_id,
  key,
  rev,
  value,
  CASE WHEN value IS NULL THEN 'forgotten' ELSE 'active' END,
  source_id,
  source_host,
  source_session,
  source_entry,
  source_url,
  updated_ms
FROM memories;

PRAGMA user_version = 2;
