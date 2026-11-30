# TRAE CLI (`traecli`) Adapter

`traecli` loads workspace-scoped hooks and MCP servers from:

```text
<workspace>/.trae/
├── cli/hooks.json   # SessionStart, PreToolUse, Stop -> btw-memory hook traecli <event>
└── mcp.json         # mcpServers.btw-memory -> btw-memory mcp stdio --workspace <workspace>
```

For `--global` installations, `btw-memory` merges cleanly into:
- `$TRAE_HOME/cli/hooks.json` (default `~/.trae/cli/hooks.json`)
- `$TRAE_HOME/traecli.toml` (`[mcp_servers.btw-memory]`, default `~/.trae/traecli.toml`)

Use `btw-memory setup --hosts traecli --workspace <DIR> --dry-run` to preview and `--apply` to install safely without overwriting existing hooks or MCP servers.

Verified contract (`traecli 0.217+`):
- `SessionStart` returns `{"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "..."}}`
- `PreToolUse` matches `^mcp__(btw[-_]memory|agent[-_]memory)__(memory|session_search|memory_policy)$` and returns `hookSpecificOutput.updatedInput` with one-time `_binding`
- `MCP tools/call` double-checks `_binding` and `params._meta.sessionId` / `x-codex-turn-metadata.session_id`, and syncs live rollout messages from `transcript_path` before evidence verification
- `Stop` incrementally archives `event_msg` `item_completed` (`UserMessage` / `AgentMessage`) records with `last_assistant_message` flush-race fallback and skips `--ephemeral` sessions (`transcript_path: null`)
