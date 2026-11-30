# Host Adapters

## Pi Agent (`>= 1.7`)

Installed at `<workspace>/.pi/extensions/btw-memory/index.ts` (workspace-scoped) or `~/.pi/agent/extensions/btw-memory/index.ts` (global).

- **Tools**: Registers native `memory`, `session_search`, and `memory_policy` tools via `pi.registerTool`.
- **Snapshot freezing**: Defers snapshot open until the first `before_agent_start` so Botmux group vs P2P chat headers are visible, then freezes the snapshot per `sessionId` to preserve prompt cache prefixes.
- **Turn settlement**: Captures `lastStopReason` in `agent_end` and validates `!event.aborted && lastStopReason !== "error"` in `agent_settled` before archiving visible `user`/`assistant` text blocks from the active branch only (`thinking`, `image`, `toolCall`, and `toolResult` are excluded).
- **Private mode**: `--no-session` (`!ctx.sessionManager.getSessionFile()`) or `BTW_MEMORY_PRIVATE=1` disables all writes, archiving, and queueing.

## Antigravity CLI (`agy >= 1.5`)

Installed as a native workspace plugin at `<workspace>/.agents/plugins/btw-memory/`:

```text
.agents/plugins/btw-memory/
├── plugin.json       # Declares native plugin "btw-memory"
├── hooks.json        # SessionStart, PreToolUse, Stop -> btw-memory --home ... hook agy <event>
└── mcp_config.json   # stdio MCP server -> btw-memory --home ... mcp stdio --workspace ...
```

- **`PreToolUse` + `_meta` double verification**: `PreToolUse` injects a short-lived single-use `_binding` handle into `call_mcp_tool.Arguments` (or top-level args for eager tools) for `memory`, `session_search`, and `memory_policy`. The stdio MCP server verifies `_binding` (SHA-256 hash stored, plaintext never logged) and cross-checks `params._meta["antigravity.google/conversation_id"]` plus the pinned `--workspace`.
- **`Stop` safety**: Archives only when `fullyIdle === true && terminationReason === "NO_TOOL_CALL" && !error && !continuationActive`, handles half-written trailing lines and `transcript_full.jsonl` fallback, and always returns `{"decision": "stop"}`.

## Adding Claude Code / Codex CLI

Both hosts follow the exact same contract:
1. `SessionStart` hook → call `btw-memory bridge open` and return host-specific additional context.
2. MCP stdio server → register `btw-memory mcp stdio --workspace <DIR>`.
3. `Stop` hook → incrementally parse the host transcript and pipe a v1 `turn_settled` JSON event into `btw-memory bridge ingest`.
