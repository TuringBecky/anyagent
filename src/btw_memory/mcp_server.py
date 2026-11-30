"""Zero-dependency JSON-RPC 2.0 stdio MCP server exposing memory and session_search."""

from __future__ import annotations

import json
import os
import sys
from typing import Any

from .agy_hook import consume_binding, read_agy_live_tail
from .ingest import _load_cursor
from .project import ProjectResolutionError, resolve_project_root
from .store import MemoryStore
from .tools import ToolContext, execute_memory_tool, execute_policy_tool, execute_session_search
from .traecli_hook import read_traecli_live_tail


def _extract_meta_session_id(meta: dict[str, Any]) -> str:
    """Extract authentic host-injected session/conversation ID from Agy or TRAE/Codex MCP _meta."""
    for key in ("antigravity.google/conversation_id", "sessionId", "threadId"):
        val = str(meta.get(key) or "").strip()
        if val:
            return val
    turn_meta = meta.get("x-codex-turn-metadata")
    if isinstance(turn_meta, dict):
        for key in ("session_id", "thread_id"):
            val = str(turn_meta.get(key) or "").strip()
            if val:
                return val
    return ""


TOOLS_SPEC = [
    {
        "name": "memory",
        "description": (
            "Save, list, update, forget, or inspect revision history of verified long-term preferences and shared conventions. "
            "Do not store temporary one-off requests, guesses, or credentials. "
            "Always provide evidence.quote (and optional evidence.entry) from the current conversation when action='put'."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["put", "list", "forget", "history"]},
                "scope": {"type": "string", "enum": ["user", "project", "context", "chat"]},
                "key": {
                    "type": "string",
                    "description": "Stable lowercase dotted key, e.g. package.manager or output.report_order.",
                },
                "value": {"type": "string", "description": "Concise factual rule/preference (required for put)."},
                "expected_rev": {
                    "type": "integer",
                    "description": "0 to create a new key; current rev from snapshot or memory(list) to update/forget.",
                },
                "limit": {
                    "type": "integer",
                    "description": "Max history rows to return when action='history' (default 20, max 50).",
                },
                "evidence": {
                    "type": "object",
                    "properties": {
                        "quote": {"type": "string", "description": "Exact substring from the user message supporting this fact."},
                        "entry": {"type": "string", "description": "Optional message entry ID if known."},
                    },
                },
                "_binding": {
                    "type": "string",
                    "description": "Internal adapter-injected session binding handle. Do not fabricate.",
                },
            },
            "required": ["action", "scope"],
        },
    },
    {
        "name": "session_search",
        "description": (
            "Search archived conversation and ingested external evidence history in the current project "
            "(full-text FTS5 query or around_entry window). Use when asked about prior decisions, reasons, or 'last time'."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Literal search keywords (Chinese or English)."},
                "limit": {"type": "integer", "description": "Max hits (default 5, max 5)."},
                "context_id": {"type": "string", "description": "Optional logical context filter (local/P2P sessions only)."},
                "host": {"type": "string", "description": "Host name for around_entry mode (e.g. pi, agy, ext:meeting)."},
                "session": {"type": "string", "description": "Session ID for around_entry mode."},
                "around_entry": {"type": "string", "description": "Entry ID to fetch surrounding messages around."},
                "window": {"type": "integer", "description": "Messages before/after around_entry (default 2, max 5)."},
                "_binding": {
                    "type": "string",
                    "description": "Internal adapter-injected session binding handle. Do not fabricate.",
                },
            },
        },
    },
    {
        "name": "memory_policy",
        "description": (
            "Manage channel-to-context bindings, channel memory muting, and dynamic privacy deny rules conversationally. "
            "Before bind_context, call action='list_contexts' to reuse existing context IDs and prevent name fragmentation. "
            "Mutating actions in remote chats require verified owner/admin human evidence."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": [
                        "list_contexts",
                        "bind_context",
                        "unbind_context",
                        "mute_channel",
                        "unmute_channel",
                        "add_deny",
                        "remove_deny",
                        "list_policies",
                    ],
                },
                "query": {"type": "string", "description": "Optional filter for list_contexts."},
                "context_id": {"type": "string", "description": "Logical context ID for bind_context (lowercase a-z0-9._-)."},
                "display_name": {"type": "string", "description": "Human-friendly display name for the logical context."},
                "aliases": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional aliases for disambiguation across channels.",
                },
                "chat_id": {"type": "string", "description": "Optional target channel ID (local/P2P admin only; group chats always target themselves)."},
                "kind": {"type": "string", "enum": ["deny_keyword", "deny_pattern"], "description": "Rule kind for add_deny/remove_deny."},
                "value": {"type": "string", "description": "Keyword or regex pattern for add_deny/remove_deny."},
                "evidence": {
                    "type": "object",
                    "properties": {
                        "quote": {"type": "string", "description": "Exact substring from the admin user message requesting this policy change."},
                        "entry": {"type": "string", "description": "Optional message entry ID if known."},
                    },
                },
                "_binding": {
                    "type": "string",
                    "description": "Internal adapter-injected session binding handle. Do not fabricate.",
                },
            },
            "required": ["action"],
        },
    },
]


class StdioMcpServer:
    def __init__(self, store: MemoryStore, *, pinned_workspace: str | None = None) -> None:
        self.store = store
        self.pinned_project = ""
        if pinned_workspace:
            try:
                self.pinned_project = resolve_project_root(pinned_workspace, store.cfg)
            except ProjectResolutionError:
                self.pinned_project = ""

    def resolve_tool_context(self, tool_name: str, arguments: dict[str, Any], meta: dict[str, Any]) -> tuple[ToolContext | None, dict[str, Any] | None]:
        meta_conv_id = _extract_meta_session_id(meta)
        meta_artifacts = str(meta.get("antigravity.google/artifacts_dir") or "").strip()
        token = arguments.get("_binding")

        bound: dict[str, Any] | None = None
        if isinstance(token, str) and token.strip():
            bound = consume_binding(
                self.store,
                token=token.strip(),
                expected_tool_name=tool_name,
                meta_conversation_id=meta_conv_id,
                pinned_project=self.pinned_project,
            )
            if bound is None:
                return None, {
                    "ok": False,
                    "error": {
                        "code": "INVALID_BINDING",
                        "message": "session binding token is invalid, expired, already used, or mismatched",
                    },
                }

        # Fallback to authentic host-injected _meta session/conversation ID matched against SessionStart DB row
        if bound is None and meta_conv_id:
            self.store.ensure_initialized()
            with self.store.read_conn() as con:
                if self.pinned_project:
                    row = con.execute(
                        "SELECT * FROM sessions WHERE host IN ('agy', 'traecli') AND native_id = ? AND project = ? ORDER BY updated_ms DESC LIMIT 1",
                        (meta_conv_id, self.pinned_project),
                    ).fetchone()
                else:
                    rows = con.execute(
                        "SELECT * FROM sessions WHERE host IN ('agy', 'traecli') AND native_id = ?",
                        (meta_conv_id,),
                    ).fetchall()
                    row = rows[0] if len(rows) == 1 else None
            if row is not None:
                cur = _load_cursor(row["cursor"])
                tpath = str(cur.get("transcript_path") or "")
                if not tpath and row["host"] == "agy" and meta_artifacts:
                    cand = os.path.join(meta_artifacts, ".system_generated", "logs", "transcript_full.jsonl")
                    if os.path.isfile(cand):
                        tpath = cand
                bound = {
                    "host": row["host"],
                    "native_id": row["native_id"],
                    "project": row["project"],
                    "transcript_path": tpath,
                    "chat_type": row["chat_type"],
                    "chat_id": row["chat_id"],
                    "context_id": row["context_id"],
                    "actor_id": row["actor_id"],
                }

        if bound is None:
            return None, {
                "ok": False,
                "error": {
                    "code": "UNBOUND_SESSION",
                    "message": "refusing memory/search without verified per-session host binding (check SessionStart/PreToolUse hooks)",
                },
            }

        live_msgs: tuple[dict[str, Any], ...] = ()
        cur_turn_key: str | None = None
        if (tool_name == "memory" and str(arguments.get("action") or "").lower() == "put") or tool_name == "memory_policy":
            tpath = str(bound.get("transcript_path") or "")
            if tpath:
                if bound["host"] == "traecli":
                    tail = read_traecli_live_tail(tpath, max_messages=20)
                else:
                    tail = read_agy_live_tail(tpath, max_messages=20)
                live_msgs = tuple(tail)
                for m in reversed(tail):
                    if m.get("role") == "user" and m.get("turn_key"):
                        cur_turn_key = str(m["turn_key"])
                        break

        ctx = ToolContext(
            host=str(bound["host"]),
            native_id=str(bound["native_id"]),
            project=str(bound["project"]),
            chat_type=str(bound.get("chat_type") or "local"),
            chat_id=str(bound.get("chat_id") or ""),
            context_id=str(bound.get("context_id") or ""),
            actor_id=str(bound.get("actor_id") or self.store.cfg.identity.local_actor_id),
            private=False,
            live_messages=live_msgs,
            current_turn_key=cur_turn_key,
        )
        return ctx, None

    def handle_request(self, req: dict[str, Any]) -> dict[str, Any] | None:
        rid = req.get("id")
        method = str(req.get("method") or "")
        params = req.get("params") if isinstance(req.get("params"), dict) else {}

        if method == "notifications/initialized" or method.startswith("notifications/"):
            return None

        if method == "server/discover":
            return {"jsonrpc": "2.0", "id": rid, "result": {}}

        if method == "initialize":
            proto = str(params.get("protocolVersion") or "2024-11-05")
            return {
                "jsonrpc": "2.0",
                "id": rid,
                "result": {
                    "protocolVersion": proto,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "btw-memory", "version": "0.3.0"},
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": rid, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS_SPEC}}

        if method == "tools/call":
            tool_name = str(params.get("name") or "")
            raw_args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}

            if tool_name not in ("memory", "session_search", "memory_policy"):
                return {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {
                        "isError": True,
                        "content": [{"type": "text", "text": json.dumps({"ok": False, "error": {"code": "UNKNOWN_TOOL", "message": f"unknown tool: {tool_name}"}}, ensure_ascii=False)}],
                    },
                }

            ctx, err = self.resolve_tool_context(tool_name, raw_args, meta)
            if err is not None or ctx is None:
                return {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {
                        "isError": True,
                        "content": [{"type": "text", "text": json.dumps(err, ensure_ascii=False)}],
                    },
                }

            clean_args = {k: v for k, v in raw_args.items() if k != "_binding"}
            if tool_name == "memory":
                result = execute_memory_tool(self.store, ctx, clean_args)
            elif tool_name == "session_search":
                result = execute_session_search(self.store, ctx, clean_args)
            else:
                result = execute_policy_tool(self.store, ctx, clean_args)

            return {
                "jsonrpc": "2.0",
                "id": rid,
                "result": {
                    "isError": not bool(result.get("ok")),
                    "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
                },
            }

        if rid is not None:
            return {
                "jsonrpc": "2.0",
                "id": rid,
                "error": {"code": -32601, "message": f"method not found: {method}"},
            }
        return None

    def serve_stdio(self) -> int:
        for line in sys.stdin:
            s = line.strip()
            if not s:
                continue
            try:
                req = json.loads(s)
            except json.JSONDecodeError:
                continue
            if not isinstance(req, dict):
                continue
            resp = self.handle_request(req)
            if resp is not None:
                sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
                sys.stdout.flush()
        return 0
