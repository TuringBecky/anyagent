# AGENTS.md — Development Guide for `btw-memory`

This file is the working reference for AI coding agents developing `btw-memory`. Follow every constraint below strictly.

---

## 1. Project Identity & Non-Negotiables

`btw-memory` is a **zero-dependency, local-first, cross-Agent CLI automatic memory engine** (SQLite WAL + FTS5 `trigram`), aligned with Hermes behavior and designed to be open-source and general-purpose.

1. **Zero third-party runtime dependencies**: `src/btw_memory/` MUST stay pure Python 3.11+ standard library (`pyproject.toml` `dependencies = []`). No daemon, no TCP/UDP ports, `<30ms` hook cold start.
2. **SQLite is the single source of truth**: All memories, history, messages, FTS5 indexes, and dynamic policies live in `state.db` (`<workspace>/.btw-memory/state.db` or `~/.btw-memory/state.db`). Never read or write user workspace Markdown files (`AGENTS.md`, `USER.md`, etc.) at runtime; `btw-memory export` is strictly one-way read-only.
3. **Zero environment variables for normal usage**: Keep automatic `.btw-memory/` discovery working from `--workspace` and `cwd` without requiring `BTW_MEMORY_HOME`.
4. **General-purpose & open-source hygiene**: NEVER hardcode company/internal domains, personal usernames/emails/open_ids, specific team/PMO/business jargon, local absolute paths, or real credentials in `src/`, `tests/`, `docs/`, or `examples/`.
5. **Preserve user data on uninstall & migration**: Uninstalling adapters must NEVER delete `state.db` unless `--purge-db` / `--purge-data` is explicitly passed. Schema migrations must automatically back up `state.db.bak.v<N>.<ts>` before altering schema.

---

## 2. Repository Map

| Path | Responsibility |
| :--- | :--- |
| `src/btw_memory/config.py` | TOML config loader, `DEFAULT_CONFIG_TOML`, `.btw-memory/` auto-discovery, `PRIVACY_PRESETS` (`none`, `workplace`). |
| `src/btw_memory/store.py` | SQLite WAL connection management, `SCHEMA_VERSION`, `MIGRATIONS` runner + backup, FTS5 `trigram` probe, `memory_history` recorder, structured `logs/metrics.jsonl` logger. |
| `src/btw_memory/migrations/` | Append-only SQL migrations (`001_init.sql`, `002_v2_contexts_history_sources.sql`, `003_v3_dynamic_policies.sql`). |
| `src/btw_memory/project.py` | Canonical `os.path.realpath()` project root resolution (Git root / `registered_workspaces`), scope ID formatting (`user:`, `project:`, `ctx:`, `chat:`), actor identity normalization. |
| `src/btw_memory/evidence.py` | Botmux XML envelope parser (`<user_message>`, `<sender>`, `<chatId>`, `<mentions>`), secret/privacy content filters, memory key validator, session-branch evidence verification. |
| `src/btw_memory/policy.py` | Runtime dynamic policy engine (`contexts`, `channel_bindings`, `policy_rules`, `maintenance_state`), `isolate_group_project_writes = "auto"` detection, fail-closed Owner/Admin authorization, in-memory live evidence check for unmuting. |
| `src/btw_memory/ingest.py` | Frozen opening snapshot + resident instructions (`build_resident_instructions`, `render_snapshot`), `session_open`, atomic/idempotent `ingest_turn_settled`, `ingest_external_source`, pending-lock spool/replay, lazy `trigger_consolidate` checkpoint. |
| `src/btw_memory/tools.py` | Core tool executors: `execute_memory_tool` (`put`/`list`/`forget`/`history`), `execute_session_search` (`query`/`around_entry` + `<3`-char CJK `instr()` fallback), `execute_policy_tool` (`memory_policy`). |
| `src/btw_memory/review.py` | Background review worker (`run_worker_once`), `explicit_http` reviewer (OpenAI Responses & Chat Completions), `fake` reviewer, and `consolidate_recent`. |
| `src/btw_memory/export.py` | Read-only Markdown/JSON digest renderer derived from SQLite. |
| `src/btw_memory/agy_hook.py` | Agy lifecycle hooks (`SessionStart`, `PreToolUse` one-time `_binding`, `Stop`), incremental JSONL transcript delta reader (with `transcript_full.jsonl` fallback), detached background spawners. |
| `src/btw_memory/traecli_hook.py` | TRAE CLI (`traecli`) lifecycle hooks (`SessionStart` `additionalContext`, `PreToolUse` `updatedInput._binding`, `Stop`), incremental rollout JSONL reader (`item_completed` `UserMessage`/`AgentMessage`), `--ephemeral` (`transcript_path: null`) privacy guard. |
| `src/btw_memory/mcp_server.py` | Zero-dependency JSON-RPC 2.0 stdio MCP server exposing `memory`, `session_search`, and `memory_policy` for Agy and TRAE CLI. |
| `src/btw_memory/adapters/pi/index.ts` | Pi (`>= 1.7`) native TypeScript extension (`session_start`, `session_tree`, `before_agent_start`, `agent_end`, `agent_settled`, native tools `memory`, `session_search`, `memory_policy`). |
| `src/btw_memory/installer.py` | Reversible dry-run/apply `setup`, `teardown`, `install`, `uninstall`, `.gitignore` helper, fresh-config `git config user.email` auto-seeding. |
| `src/btw_memory/cli.py` | `btw-memory` (alias `memctl`) CLI entrypoint, `policy` subcommands, `doctor`, `bridge`, `hook`, `mcp stdio`. |
| `bin/btw-memory`, `bin/memctl` | Zero-install executable wrappers pointing to `src/`. |
| `scripts/install.sh`, `scripts/uninstall.sh` | One-command shell installer (`--link` for local dev) and uninstaller. |
| `tests/{unit,contract,e2e}/` | Offline `unittest` suite covering core invariants, v2/v3 contracts, migrations, CLI, hooks, and stdio MCP. |

---

## 3. Core Architectural Invariants & Guardrails

Do not weaken or bypass any of these invariants when adding features:

### Data, Paths & Migrations
- **Always normalize paths with `os.path.realpath()`**: Workspaces may live behind symlinks; canonical project identity must be identical regardless of symlink path.
- **Append-only migrations**: NEVER edit existing SQL files in `src/btw_memory/migrations/`. To change the schema:
  1. Add `00N_<name>.sql` ending with `PRAGMA user_version = N;`.
  2. Bump `SCHEMA_VERSION` and register `(N, "00N_<name>.sql")` in `src/btw_memory/store.py`.
  3. Add a contract test that constructs a genuine `v(N-1)` DB, runs `ensure_initialized()`, and asserts backup creation + data preservation.

### Evidence, Concurrency & Background Review
- **Evidence-first writes**: Every `memory(action="put")` must verify `evidence.quote` or `evidence.entry` against visible messages in the caller's trusted session branch. Messages from non-human bots (`sender type="app"`) are always rejected.
- **Optimistic locking & tombstones**: `put` and `forget` require integer `expected_rev`. `forget` writes `value = NULL` with `rev + 1` (tombstone) and logs `status = 'forgotten'` in `memory_history`.
- **Background review safety**: `review.py` is strictly `put`-only (never deletes/forgets), must re-verify evidence and privacy rules server-side, must NEVER resurrect tombstones, must NEVER overwrite newer foreground evidence with older timestamps, and must NEVER scrape host CLI auth files.
- **OpenAI Responses compatibility**: When calling OpenAI Responses gateways (e.g., LiteLLM), omit `reasoning` unless `reasoning_effort` is explicitly set (some gateways reject `effort = "none"`).

### Privacy, Multi-User Groups & Dynamic Policies
- **Private & muted sessions leave zero trace**: Private sessions (`pi --no-session`, `BTW_MEMORY_PRIVATE=1`, or unknown `private` flag) and muted group channels (`channel_bindings.muted = 1`) must skip DB writes, FTS indexing, and review queueing. Unmuting conversationally relies on in-memory `verify_live_human_evidence()`.
- **Group isolation**: Multi-user groups never inject `user:*` memories (unless `group_inject_user_memory = true`) and `session_search` in groups never sees `private_actor` (P2P/local) or unrelated `context_id` sessions.
- **Dynamic DB policy precedence**: Rows in `channel_bindings` always override static `[contexts.channels]` (including explicit `unbind_context` rows where `context_id = ''`). Do NOT pre-resolve static `[contexts.channels]` into `ToolContext.context_id` before `resolve_effective_channel_state()` runs.
- **Fail-closed admin auth**: Mutating `memory_policy` actions in remote chats (`group` / `p2p`) require verified live human speaker evidence matching `[identity] owner_open_ids`, `owner_emails`, or dynamic `policy_rules(kind='admin_actor')`. Unconfigured workspaces fail closed with `ADMIN_NOT_CONFIGURED`; non-owners get `PERMISSION_DENIED`.
- **Logging & permissions**: `logs/metrics.jsonl` records counters, latencies, and error codes ONLY — never log conversation plaintext, memory values, `_binding` tokens, or API keys. Keep directories `0700` and DB/config/key/log files `0600`.

### Host Adapter Contracts
- **Pi (`index.ts`)**:
  - `agent_settled` only provides `{ aborted }`; capture `lastStopReason` in `agent_end` and require `!aborted && lastStopReason !== "error"`.
  - Detect `--no-session` via `!ctx.sessionManager.getSessionFile()`.
  - Defer `loadFrozenSnapshotOnce()` until the first `before_agent_start` so Botmux group headers (`<chatId>`, `<mentions>`) are visible before deciding whether to inject `USER FACTS`.
  - Keep `before_agent_start` idempotent (check `[btw-memory 规则]` and `[btw-memory 状态]` before appending).
- **Agy (`agy_hook.py`, `mcp_server.py`, `installer.py`)**:
  - Workspace-scoped MCP requires a native plugin under `.agents/plugins/btw-memory/{plugin.json,hooks.json,mcp_config.json}`.
  - Lazy MCP tool invocations arrive at `PreToolUse` with `toolCall.name == "call_mcp_tool"` — inject `_binding` inside `overwrite.Arguments` (while keeping top-level `overwrite._binding` for eager tools), and support all three tools: `memory`, `session_search`, `memory_policy`.
  - `Stop` hook must only archive on `fullyIdle === true && terminationReason === "NO_TOOL_CALL" && !error && !continuationActive` and must ALWAYS return `{"decision": "stop"}`.
- **TRAE CLI (`traecli_hook.py`, `mcp_server.py`, `installer.py`)**:
  - Workspace-scoped install merges cleanly into `.trae/cli/hooks.json` (note: legacy `.trae/hooks.json` is ignored by modern `traecli`) and `.trae/mcp.json`; global install merges into `$TRAE_HOME/cli/hooks.json` and `$TRAE_HOME/traecli.toml` (`[mcp_servers.btw-memory]`). Always preserve existing user hooks and MCP servers on both install and uninstall.
  - `SessionStart` returns `hookSpecificOutput.additionalContext`; `PreToolUse` returns `hookSpecificOutput.updatedInput` with `_binding`; `MCP tools/call` cross-checks `_meta.sessionId` / `x-codex-turn-metadata.session_id`.
  - `--ephemeral` sets `transcript_path: null` — treat null/empty `transcript_path` as private with zero DB/FTS trace. Rollout parsing prefers `event_msg` `item_completed` (`UserMessage`/`AgentMessage`) to exclude `<system-reminder>` / `<environment_context>` wrappers.

---

## 4. Development & Verification Workflow

### Standard Commands
```bash
# Link CLI to your working checkout (for manual testing)
./scripts/install.sh --link

# Syntax check + full offline test suite (required before finishing any task)
make check
# or verbose:
python3 -m unittest discover -s tests -p 'test_*.py' -v
```

### Packaging & Release Consistency
- Keep package data in sync: any new files under `migrations/` or `adapters/` must match `[tool.setuptools.package-data]` in `pyproject.toml`.
- Verify non-editable packaging when touching `pyproject.toml`, `installer.py`, migrations, or adapter templates (mirrors `.github/workflows/ci.yml`):
  ```bash
  python3 -m pip install --no-build-isolation --no-deps .
  btw-memory --version
  ```
- When bumping a release version, update all four places together:
  1. `src/btw_memory/__init__.py` (`__version__`)
  2. `pyproject.toml` (`version`)
  3. `src/btw_memory/mcp_server.py` (`serverInfo.version`)
  4. `CHANGELOG.md`
- Whenever `src/btw_memory/adapters/pi/index.ts` or Agy plugin generation in `installer.py` changes, remind users (or re-run on local test workspaces) to refresh installed adapters via `btw-memory install --host pi|agy --workspace <DIR> --apply`.

### Testing & Commit Hygiene
- Every new feature or bugfix MUST include deterministic offline tests in `tests/` (unit, contract, or offline E2E). Never depend on live network calls in the default `unittest` suite.
- For secret-filter unit tests, construct synthetic tokens via concatenation (e.g., `"sk-" + "0123456789abcdef01234567"`) to avoid false positives in secret scanners.
- Before committing:
  1. Run `make check` and confirm all tests pass.
  2. Review `git status` and `git diff --cached` to ensure no private paths, real keys, temp DBs, or `.bak.*` files are staged.
  3. Stage files explicitly (`git add -- <paths>`) rather than blind `git add -A`.
