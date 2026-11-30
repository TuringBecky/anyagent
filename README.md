# btw-memory

[![CI](https://github.com/turingbecky/btw-memory/actions/workflows/ci.yml/badge.svg)](https://github.com/turingbecky/btw-memory/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/)

**Zero-dependency, local-first, cross-Agent CLI automatic memory — aligned with Hermes.**

[English](README.md) · [简体中文](README.zh-CN.md)

Tell one coding agent *"This repo uses pnpm because CI checks pnpm-lock.yaml."* Open a different CLI days later in the same repository and ask *"Install dependencies"* — it picks `pnpm`, and when you ask *"Why not npm?"*, it cites your exact original message. Tell it *"Just use npm for today's demo"* — it obeys without corrupting your long-term rule.

---

## Why `btw-memory`?

| Design Choice | What You Get |
| :--- | :--- |
| **Zero runtime dependencies** | Pure Python 3.11+ stdlib + SQLite WAL + FTS5 `trigram`. No daemon, no open TCP ports, no virtualenv, `<30ms` hook cold start. |
| **Hermes-aligned behavior** | On-the-spot `memory` tool (no need to say "remember this"), frozen session-start snapshot (prompt-cache friendly), FTS5 full-text + `<3`-char CJK fallback (`session_search`), and optional async background review every 10 user turns. |
| **Evidence-first & conflict-safe** | Every memory write is verified against the current trusted session branch, protected by `expected_rev` optimistic locking, character budgets, secret filtering, and tombstone anti-resurrection. |
| **Workspace or global isolation** | Auto-discovers `<workspace>/.btw-memory/` with **zero environment variables**, or uses `~/.btw-memory/` globally. Ideal for per-bot / per-project isolation. |
| **Multi-user & multi-context safe** | Native Botmux `<sender>` / `<chatId>` attribution + dynamic channel-to-context routing (`1 logical context × N channels × N people`): `isolate_group_project_writes = "auto"` automatically activates once `>=2` groups or any context binding exists; private DMs never leak into groups; bots (`sender type="app"`) are rejected; `[privacy] preset = "workplace"` + dynamic deny-lists block sensitive content end-to-end. |
| **Conversational policy control** | Manage channel bindings, channel muting (`mute_channel`/`unmute_channel`), and dynamic privacy rules directly in chat via `memory_policy` (strict Owner/Admin engine-level auth, alias disambiguation, zero-config TOML edits) or via `btw-memory policy`. |
| **External feeds & revision history** | Unified `btw-memory ingest-source` (channels, meeting minutes, doc comments with clickable `source_url`), full `[active]`/`[superseded]`/`[forgotten]` revision history (`memory(action="history")`), read-only Markdown `export`, and on-demand or lazy periodic `consolidate`. |

### Supported Agent CLIs

| Host CLI | Integration | Status |
| :--- | :--- | :--- |
| **Pi Agent** (`>= 1.7`) | Native TypeScript extension (`.pi/extensions/btw-memory/`) | Verified E2E |
| **Antigravity CLI (`agy`)** (`>= 1.5`) | Native Workspace Plugin (`.agents/plugins/btw-memory/`: Hooks + stdio MCP) | Verified E2E |
| **TRAE CLI (`traecli`)** (`>= 0.217`) | Native Hooks (`.trae/cli/hooks.json`) + MCP (`.trae/mcp.json` / `traecli.toml`) | Verified E2E |
| **Claude Code / Codex CLI** | Standard `hook` / `mcp stdio` protocol ready | Planned ([adapter guide](docs/adapters.md)) |

---

## Quick Install

Requires **Python 3.11+** with SQLite FTS5 `trigram` support (built into modern macOS and Linux Python builds).

### Option A: One-command shell install (fastest, no pip/venv)

From a local clone:

```bash
git clone https://github.com/turingbecky/btw-memory.git
cd btw-memory
./scripts/install.sh
```

Or install directly from GitHub (`curl`, zero extra flags):

```bash
curl -fsSL https://raw.githubusercontent.com/turingbecky/btw-memory/main/scripts/install.sh | bash
```

### Option B: `pip` / `pipx` / `uv`

```bash
pip install git+https://github.com/turingbecky/btw-memory.git
# or: pipx install git+https://github.com/turingbecky/btw-memory.git
# or: uv tool install git+https://github.com/turingbecky/btw-memory.git
```

> Both `btw-memory` and the short alias `memctl` are installed into `~/.local/bin`.

---

## Quick Setup (Zero Environment Variables)

### Per-workspace / per-bot isolated setup (recommended)

```bash
cd /path/to/your-project

# 1. Preview changes (dry-run by default)
btw-memory setup --hosts pi,agy,traecli

# 2. Apply: initializes .btw-memory/, updates .gitignore, installs Pi, Agy & TRAE CLI adapters
btw-memory setup --hosts pi,agy,traecli --apply

# 3. Verify health
btw-memory doctor
```

### Global setup (shared `~/.btw-memory/` across projects)

```bash
btw-memory setup --global --hosts pi,agy,traecli --dry-run
btw-memory setup --global --hosts pi,agy,traecli --apply
btw-memory doctor
```

---

## Everyday Usage

Once inside a configured workspace, **`btw-memory` auto-discovers `.btw-memory/` with zero environment variables**:

```bash
cd /path/to/your-project

btw-memory doctor                   # Schema, FTS5, host adapters, policies, review queue & route status
btw-memory context                  # Preview the frozen snapshot injected at session start
btw-memory search --query "pnpm"    # Full-text search archived conversations & ingested external feeds
btw-memory history --scope project  # Inspect active / superseded / forgotten revision lineage
btw-memory policy list              # Inspect dynamic channel bindings, muted channels, deny rules & admins
btw-memory policy bind --chat-id oc_1 --context proj_alpha --name "Alpha"  # Bind a channel dynamically
btw-memory export --since-days 7    # Export read-only Markdown digest (memories + history + events)
btw-memory ingest-source < feed.jsonl # Ingest external evidence (meetings, doc comments, channels)
btw-memory consolidate --since-hours 24 # Run scheduled/on-demand consolidation over recent activity
btw-memory review status            # Inspect background review jobs and token totals
btw-memory worker --once            # Manually drain pending background review jobs
btw-memory purge-session --host pi --session <ID>  # Delete a session, its FTS rows, and sole-source facts
```

---

## Background Review (Optional)

By default, every 10 completed real user turns (`interval_user_turns = 10`) enqueues a single idempotent background review job.
- Without an explicit LLM route configured, jobs safely degrade to `disabled_no_route` — on-the-spot `memory`, frozen snapshots, and `session_search` remain 100% functional at zero extra LLM cost.
- To enable background review with any OpenAI Responses / Chat Completions compatible gateway (OpenAI, LiteLLM, Ollama, vLLM), edit `.btw-memory/config.toml` (see [`examples/config.openai-review.toml`](examples/config.openai-review.toml)):

```toml
[review]
enabled = true
interval_user_turns = 10
route = "explicit_http"
max_input_tokens = 12000
max_output_tokens = 800

[review.explicit_http]
api_format = "openai-responses" # or "openai-chat"
base_url = "https://your-gateway.example.com/v1"
model = "your-model-id"
api_key_env = "BTW_MEMORY_REVIEW_API_KEY"
api_key_file = "/path/to/.btw-memory/review.key" # optional chmod 0600 file
```

---

## Quick Uninstall

Uninstalling **always preserves your SQLite `state.db`** unless you explicitly pass `--purge-db` / `--purge-data`.

```bash
# 1. Remove adapters from a workspace (preserves .btw-memory/state.db)
cd /path/to/your-project
btw-memory teardown --hosts pi,agy,traecli --apply

# 2. Remove btw-memory binary & installed files completely
./scripts/uninstall.sh

# Or remove both workspace adapters and binary in one command:
./scripts/uninstall.sh --workspace /path/to/your-project --hosts pi,agy,traecli
# Add --purge-data if you also want to delete state.db
```

If installed via `pip` / `pipx` / `uv`:
```bash
btw-memory teardown --workspace /path/to/your-project --hosts pi,agy --apply
pip uninstall -y btw-memory
```

---

## Documentation

- [Architecture & Data Model](docs/architecture.md)
- [Host Adapters (Pi, Agy, & Adding New CLIs)](docs/adapters.md)
- [Multi-User Group Chat Privacy & Botmux](docs/multi-user-groups.md)
- [Configuration Examples](examples/)
- [Security & Privacy Policy](SECURITY.md)
- [Contributing](CONTRIBUTING.md)

## License

[MIT](LICENSE)
