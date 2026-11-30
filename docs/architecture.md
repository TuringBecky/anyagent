# Architecture

`btw-memory` uses one authoritative local SQLite database (`state.db`, WAL mode) and thin per-CLI adapters. Host adapters translate lifecycle events and tool calls; all persistence, scope isolation, evidence verification, search, and review scheduling live inside `btw_memory`.

## Data Flow

```text
  Pi Agent (TS ext)       Antigravity CLI (Plugin)      TRAE CLI (.trae/cli/hooks.json + MCP)
  ├─ before_agent_start   ├─ SessionStart -> inject     ├─ SessionStart -> additionalContext
  ├─ native tools         ├─ PreToolUse -> _binding     ├─ PreToolUse -> updatedInput._binding
  └─ agent_settled        ├─ MCP stdio (3 tools)        ├─ MCP stdio (3 tools + _meta)
                          └─ Stop -> transcript delta   └─ Stop -> rollout item_completed
            └──────────────────────────┬──────────────────────────────┘
                                       ▼
                     btw-memory CLI / Bridge / MCP Server
                       (Pure Python 3.11+ stdlib, <30ms)
                                       │
          ┌────────────────────────────┼────────────────────────────┐
          ▼                            ▼                            ▼
    memories table             messages + history_fts          review_jobs queue
 (scope_id, key, value,      (SQLite FTS5 trigram +          (idempotent every N
  rev, source_id, tombstone)  <3 char instr fallback)         real user turns)
                                                                    │
                                                                    ▼ (detached worker)
                                                          explicit_http / fake /
                                                            disabled_no_route
```

## Core Invariants

1. **Canonical project identity**: Resolved from the Git top-level `realpath` (or explicitly registered non-Git workspace roots). Symlinks normalize to the exact same project ID; multi-root ambiguity is rejected.
2. **Evidence-backed writes**: `memory(action="put")` verifies `evidence.quote` / `evidence.entry` against visible messages in the caller's current trusted session branch before committing. If called before `Stop`, live branch/transcript messages are synced into `messages` without bumping `turns.ordinal`.
3. **Optimistic locking & tombstones**: `expected_rev` prevents concurrent overwrite (`CONFLICT`). `memory(action="forget")` stores `value = NULL` with `rev + 1` so replaying older history in background review never resurrects deleted facts.
4. **Idempotent turn counting**: `turns(sid, turn_key)` guarantees duplicate `Stop` / `agent_settled` events, retries, tool round-trips, and forked ancestors never double-count or trigger duplicate review jobs.
5. **No silent secret scraping**: Background review never reads host CLI auth files. Without an explicit authorized route, queued jobs record `disabled_no_route` while foreground memory and search keep working.
