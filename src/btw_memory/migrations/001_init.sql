PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS sessions (
  id TEXT PRIMARY KEY,
  host TEXT NOT NULL,
  native_id TEXT NOT NULL,
  project TEXT NOT NULL,
  chat_type TEXT NOT NULL DEFAULT 'local',
  chat_id TEXT NOT NULL DEFAULT '',
  actor_id TEXT NOT NULL DEFAULT 'owner',
  visibility TEXT NOT NULL DEFAULT 'private_actor',
  cursor TEXT,
  purged INTEGER NOT NULL DEFAULT 0,
  created_ms INTEGER NOT NULL,
  updated_ms INTEGER NOT NULL,
  UNIQUE(host, native_id, project)
);

CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY,
  sid TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  entry TEXT NOT NULL,
  parent TEXT,
  turn_key TEXT,
  role TEXT NOT NULL,
  sender_id TEXT NOT NULL DEFAULT '',
  sender_name TEXT NOT NULL DEFAULT '',
  sender_type TEXT NOT NULL DEFAULT 'user',
  body TEXT NOT NULL,
  ts_ms INTEGER NOT NULL,
  UNIQUE(sid, entry)
);

CREATE TABLE IF NOT EXISTS turns (
  sid TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  turn_key TEXT NOT NULL,
  ordinal INTEGER NOT NULL,
  ts_ms INTEGER NOT NULL,
  PRIMARY KEY(sid, turn_key),
  UNIQUE(sid, ordinal)
);

CREATE TABLE IF NOT EXISTS memories (
  scope_id TEXT NOT NULL,
  key TEXT NOT NULL,
  value TEXT,
  rev INTEGER NOT NULL,
  source_id INTEGER REFERENCES messages(id) ON DELETE SET NULL,
  source_host TEXT,
  source_session TEXT,
  source_entry TEXT,
  updated_ms INTEGER NOT NULL,
  PRIMARY KEY(scope_id, key)
);

CREATE TABLE IF NOT EXISTS review_jobs (
  sid TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  end_ordinal INTEGER NOT NULL,
  state TEXT NOT NULL,
  route TEXT,
  lease_until_ms INTEGER,
  attempts INTEGER NOT NULL DEFAULT 0,
  input_tokens INTEGER,
  output_tokens INTEGER,
  writes_count INTEGER NOT NULL DEFAULT 0,
  conflicts_count INTEGER NOT NULL DEFAULT 0,
  error_code TEXT,
  updated_ms INTEGER NOT NULL,
  PRIMARY KEY(sid, end_ordinal)
);

CREATE TABLE IF NOT EXISTS bindings (
  token_hash TEXT PRIMARY KEY,
  host TEXT NOT NULL,
  native_id TEXT NOT NULL,
  project TEXT NOT NULL,
  tool_name TEXT NOT NULL,
  transcript_path TEXT,
  chat_type TEXT NOT NULL DEFAULT 'local',
  chat_id TEXT NOT NULL DEFAULT '',
  actor_id TEXT NOT NULL DEFAULT 'owner',
  expires_ms INTEGER NOT NULL,
  used INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS msg_turn ON messages(sid, turn_key, id);
CREATE INDEX IF NOT EXISTS msg_sid_id ON messages(sid, id);
CREATE INDEX IF NOT EXISTS sess_proj_vis ON sessions(project, visibility, chat_id, actor_id);
CREATE INDEX IF NOT EXISTS mem_scope ON memories(scope_id);

CREATE VIRTUAL TABLE IF NOT EXISTS history_fts USING fts5(
  body,
  content='messages',
  content_rowid='id',
  tokenize='trigram'
);

CREATE TRIGGER IF NOT EXISTS msg_ai AFTER INSERT ON messages BEGIN
  INSERT INTO history_fts(rowid, body) VALUES (new.id, new.body);
END;

CREATE TRIGGER IF NOT EXISTS msg_ad AFTER DELETE ON messages BEGIN
  INSERT INTO history_fts(history_fts, rowid, body) VALUES ('delete', old.id, old.body);
END;

CREATE TRIGGER IF NOT EXISTS msg_au AFTER UPDATE OF body ON messages BEGIN
  INSERT INTO history_fts(history_fts, rowid, body) VALUES ('delete', old.id, old.body);
  INSERT INTO history_fts(rowid, body) VALUES (new.id, new.body);
END;

PRAGMA user_version = 1;
