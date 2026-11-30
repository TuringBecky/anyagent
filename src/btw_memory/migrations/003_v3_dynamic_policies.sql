-- Migration 003: dynamic channel bindings, context registry, runtime privacy/admin policy rules, and lazy maintenance state
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS contexts (
  project TEXT NOT NULL,
  context_id TEXT NOT NULL,
  display_name TEXT NOT NULL DEFAULT '',
  aliases_json TEXT NOT NULL DEFAULT '[]',
  updated_by TEXT NOT NULL DEFAULT '',
  updated_ms INTEGER NOT NULL,
  PRIMARY KEY(project, context_id)
);

CREATE TABLE IF NOT EXISTS channel_bindings (
  project TEXT NOT NULL,
  chat_id TEXT NOT NULL,
  context_id TEXT NOT NULL DEFAULT '',
  muted INTEGER NOT NULL DEFAULT 0,
  updated_by TEXT NOT NULL DEFAULT '',
  source_entry TEXT NOT NULL DEFAULT '',
  updated_ms INTEGER NOT NULL,
  PRIMARY KEY(project, chat_id)
);

CREATE TABLE IF NOT EXISTS policy_rules (
  project TEXT NOT NULL,
  kind TEXT NOT NULL,
  value TEXT NOT NULL,
  updated_by TEXT NOT NULL DEFAULT '',
  source_entry TEXT NOT NULL DEFAULT '',
  updated_ms INTEGER NOT NULL,
  PRIMARY KEY(project, kind, value)
);

CREATE TABLE IF NOT EXISTS maintenance_state (
  project TEXT NOT NULL,
  key TEXT NOT NULL,
  value TEXT NOT NULL,
  updated_ms INTEGER NOT NULL,
  PRIMARY KEY(project, key)
);

CREATE INDEX IF NOT EXISTS chan_bind_ctx ON channel_bindings(project, context_id);

PRAGMA user_version = 3;
