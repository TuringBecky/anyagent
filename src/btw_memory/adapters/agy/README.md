# Agy 1.5.20 Adapter (Native Workspace Plugin)

Agy 1.5.20 loads workspace-scoped MCP servers together with lifecycle hooks via a native plugin directory:

```text
<workspace>/.agents/plugins/btw-memory/
├── plugin.json
├── hooks.json
└── mcp_config.json
```

Use `btw-memory setup --hosts agy --workspace <DIR> --dry-run` to preview and `--apply` to generate these files cleanly with absolute binary and `--home` bindings.

Verified contract (Agy CLI 1.5.20):
- `SessionStart` returns `{"injectSteps": [{"systemMessage": {"systemMessage": "..."}}]}`
- `PreToolUse` matches `call_mcp_tool|mcp_btw.*memory.*`, injects one-time `_binding` into `Arguments` (lazy wrapper) or top-level (eager)
- `MCP tools/call` double-checks `_binding` and `params._meta["antigravity.google/conversation_id"]`, and performs live tail sync from `transcriptPath` before evidence verification
- `Stop` archives only on `fullyIdle === true && terminationReason === "NO_TOOL_CALL" && !error && !continuationActive` and always returns `{"decision": "stop"}`
