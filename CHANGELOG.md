# Changelog

All notable changes to `btw-memory` are documented in this file.

## [Unreleased]

### Added
- **TRAE CLI (`traecli`) first-class adapter**:
  - Added `src/btw_memory/traecli_hook.py` and `btw-memory hook traecli (open|bind|stop)` supporting `SessionStart` (`additionalContext` snapshot injection), `PreToolUse` (`updatedInput._binding` injection), and `Stop` incremental rollout archiving (`event_msg` `item_completed` `UserMessage`/`AgentMessage` with `last_assistant_message` flush-race fallback).
  - Extended `StdioMcpServer` (`mcp_server.py`) to cross-verify TRAE/Codex `_meta` (`sessionId`, `threadId`, `x-codex-turn-metadata.session_id`) and live-sync TRAE CLI rollouts for foreground `memory(put)` / `memory_policy` evidence verification.
  - Added non-destructive workspace (`.trae/cli/hooks.json` + `.trae/mcp.json`) and global (`$TRAE_HOME/cli/hooks.json` + `$TRAE_HOME/traecli.toml`) install/uninstall, `setup`/`teardown` (`--hosts pi,agy,traecli`), and `btw-memory doctor` probes while preserving pre-existing user hooks, MCP servers, and `state.db`.
  - Automatic zero-trace privacy enforcement for `traecli exec --ephemeral` (`transcript_path: null`).

## [0.3.0] - 2026-11-30

### Added
- **Conversational policy management (`memory_policy` tool + `btw-memory policy` CLI)**: Manage multi-channel shared context bindings (`bind_context` / `unbind_context`), channel memory muting (`mute_channel` / `unmute_channel`), and dynamic privacy deny-lists (`add_deny` / `remove_deny`) directly in natural language without manually editing `config.toml` or restarting the host CLI.
- **Alias disambiguation & immediate unlock**: `memory_policy(action="list_contexts")` matches existing logical contexts by ID, display name, or aliases to prevent name fragmentation; `bind_context` immediately upgrades active sessions and returns unlocked `context_facts` in the same turn.
- **Engine-level Owner/Admin authorization**: Remote chat policy mutations enforce strict fail-closed human speaker verification against configured `[identity] owner_open_ids` / `owner_emails` and dynamic `admin_actor` rules (`btw-memory policy add-admin`); non-owners and bots (`sender type="app"`) are hard-rejected.
- **Zero-trace channel muting**: Muted channels inject no historical memories, drop turns and external feeds with zero DB/FTS trace, reject `memory(put)` (`CHANNEL_MUTED`), and can still be resumed conversationally via in-memory human evidence verification (`unmute_channel`).
- **Smart automatic defaults**:
  - `isolate_group_project_writes = "auto"` (default): allows single-group setups seamlessly and automatically isolates workspace-wide `project` writes once `>=2` distinct group chats or any context binding exists.
  - Optional `[privacy] preset = "workplace"` for common HR/compensation/performance keywords out of the box.
  - `btw-memory setup --apply` automatically seeds `[identity] owner_emails` from `git config user.email` on freshly generated configs.
  - Optional lazy periodic consolidation (`[review] auto_consolidate_interval_hours`) triggered asynchronously on turn settlement without requiring cron.
- Automatic, backup-protected schema migration `v2 → v3` (`003_v3_dynamic_policies.sql`: `contexts`, `channel_bindings`, `policy_rules`, `maintenance_state`).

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
