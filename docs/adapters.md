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

## TRAE CLI (`traecli >= 0.217`)

Installed cleanly by merging into workspace-scoped or global TRAE CLI config files without overwriting existing hooks or MCP servers:

- **Workspace-scoped (`--workspace <DIR>`)**:
  - `<workspace>/.trae/cli/hooks.json` (`SessionStart`, `PreToolUse`, `Stop` → `btw-memory hook traecli <event>`)
  - `<workspace>/.trae/mcp.json` (`mcpServers["btw-memory"]` → `btw-memory mcp stdio --workspace <DIR>`)
- **Global (`--global`)**:
  - `$TRAE_HOME/cli/hooks.json` (default `~/.trae/cli/hooks.json`)
  - `$TRAE_HOME/traecli.toml` (`[mcp_servers.btw-memory]`, default `~/.trae/traecli.toml`)

Key behaviors:
- **`SessionStart` injection**: Returns `{"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "..."}}`.
- **`PreToolUse` + `_meta` double verification**: `PreToolUse` matches `^mcp__(btw[-_]memory|agent[-_]memory)__(memory|session_search|memory_policy)$` and returns `hookSpecificOutput.updatedInput` injecting a one-time `_binding`. The stdio MCP server cross-checks `_binding` against `params._meta.sessionId` / `x-codex-turn-metadata.session_id` and performs live rollout evidence sync from `transcript_path`.
- **`Stop` & ephemeral safety**: Incrementally parses `event_msg` `item_completed` (`UserMessage` / `AgentMessage`) rollout entries (ignoring `<system-reminder>`, `<environment_context>`, reasoning, and tool outputs) with `last_assistant_message` flush-race fallback. `traecli exec --ephemeral` (`transcript_path: null`) leaves zero DB/FTS trace.

## Adding Claude Code / Codex CLI

Both hosts follow the exact same contract:
1. `SessionStart` hook → call `btw-memory bridge open` and return host-specific additional context.
2. MCP stdio server → register `btw-memory mcp stdio --workspace <DIR>`.
3. `Stop` hook → incrementally parse the host transcript and pipe a v1 `turn_settled` JSON event into `btw-memory bridge ingest`.
