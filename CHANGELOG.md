# Changelog

All notable changes to `btw-memory` are documented in this file.

## [0.2.0] - 2026-11-30

### Added
- **Logical context routing (`scope="context"` + `[contexts.channels]`)**: Map multiple chat channels to one shared logical context (`1 context × N channels × N people`) while keeping unrelated contexts and private DMs strictly isolated. Optional `isolate_group_project_writes = true` prevents group chats on multi-project bots from writing workspace-global `project` memories.
- **External evidence ingestion (`btw-memory ingest-source`)**: Unified JSON/NDJSON ingestion for external feeds (passive channels, meeting minutes, document comments, issue trackers) into the same SQLite + FTS5 `trigram` index, preserving clickable `source_url` pointers without perturbing interactive turn counters.
- **Configurable privacy deny-list (`[privacy] deny_keywords` / `deny_patterns`)**: Case-insensitive keyword and regex filtering enforced uniformly across interactive ingestion, external feeds, `memory(put)`, and background consolidation/review.
- **Memory revision lineage (`memory_history` + `memory(action="history")` + `btw-memory history`)**: Full `[active]` / `[superseded]` / `[forgotten]` audit trail with `source_url` and `host:session:entry` citations.
- **Human-auditable export & scheduled consolidation (`btw-memory export` / `btw-memory consolidate`)**: Derive read-only Markdown/JSON views from SQLite without splitting source of truth, and run time-window consolidation across recent sessions and external feeds.
- Automatic, backup-protected schema migration `v1 → v2` (`002_v2_contexts_history_sources.sql`).

## [0.1.0] - 2026-11-30

### Added
- Zero-dependency Python 3.11+ core engine (`btw-memory` / `memctl` alias) backed by SQLite WAL + FTS5 `trigram` (with `<3`-char `instr()` fallback for short CJK queries).
- Hermes-aligned memory contracts: on-the-spot `memory` tool (`put`/`list`/`forget` with mandatory session evidence, optimistic `expected_rev` locking, character budgets, and tombstone anti-resurrection) and project-scoped `session_search` (`query` / `around_entry`).
- Pi 1.7+ native TypeScript extension adapter (`session_start`, `session_tree`, `before_agent_start`, `agent_end`, `agent_settled`, native `memory` and `session_search` tools).
- Antigravity CLI (`agy` 1.5+) native workspace Plugin adapter (`SessionStart`, `PreToolUse` one-time `_binding` injection, `Stop` incremental transcript archiving, and zero-dependency stdio MCP server).
- Multi-user group chat safety (Botmux `<sender>` / `<chatId>` parsing): prevents private DM preferences and history from leaking into group chats, attributes per-turn human speakers, and rejects non-human (`sender type="app"`) writes.
- Asynchronous background review worker every N user turns (`interval_user_turns = 10`) supporting OpenAI Responses / Chat Completions compatible gateways (including LiteLLM, OpenAI, Ollama) and clean `disabled_no_route` degradation.
- Zero-env-var `.btw-memory/` auto-discovery, `btw-memory setup` / `teardown`, and one-command `scripts/install.sh` / `scripts/uninstall.sh`.
