"""Core memory and session_search tool implementations with strict scope/evidence/rev enforcement."""

from __future__ import annotations

from dataclasses import dataclass
import sqlite3
from typing import Any

from .evidence import contains_secret, validate_memory_key, verify_evidence_in_session
from .ingest import sync_live_messages
from .project import make_chat_scope, make_project_scope, make_user_scope
from .store import MemoryStore, now_ms


@dataclass(frozen=True)
class ToolContext:
    host: str
    native_id: str
    project: str
    chat_type: str = "local"  # "local" | "p2p" | "group"
    chat_id: str = ""
    actor_id: str = "owner"
    private: bool = False
    live_messages: tuple[dict[str, Any], ...] = ()
    current_turn_key: str | None = None


def _err(code: str, message: str, **extra: Any) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    err.update(extra)
    return {"ok": False, "error": err}


def _scope_id_and_budget(store: MemoryStore, ctx: ToolContext, scope: str, actor_override: str = "") -> tuple[str | None, int, str | None]:
    cfg = store.cfg
    if scope == "user":
        effective_actor = actor_override or ctx.actor_id
        if not effective_actor or effective_actor.startswith("app:"):
            return None, 0, "cannot determine authentic human actor for user scope"
        return make_user_scope(effective_actor), cfg.budgets.user_chars, None
    if scope == "project":
        return make_project_scope(ctx.project), cfg.budgets.project_chars, None
    if scope == "chat":
        if ctx.chat_type != "group" or not ctx.chat_id:
            return None, 0, "chat scope is only available inside a group chat session"
        return make_chat_scope(ctx.project, ctx.chat_id), cfg.budgets.chat_chars, None
    return None, 0, f"invalid scope: {scope!r} (allowed: user, project, chat)"


def _calc_scope_chars(con: sqlite3.Connection, scope_id: str, *, replace_key: str | None = None, new_value: str | None = None) -> int:
    rows = con.execute(
        "SELECT key, value, rev FROM memories WHERE scope_id = ? AND value IS NOT NULL",
        (scope_id,),
    ).fetchall()
    lines: list[str] = []
    replaced = False
    for r in rows:
        k = r["key"]
        if replace_key is not None and k == replace_key:
            replaced = True
            if new_value is not None:
                lines.append(f"- {k} (rev={r['rev'] + 1}): {new_value}")
        else:
            lines.append(f"- {k} (rev={r['rev']}): {r['value']}")
    if replace_key is not None and not replaced and new_value is not None:
        lines.append(f"- {replace_key} (rev=1): {new_value}")
    return len("\n".join(lines))


def execute_memory_tool(store: MemoryStore, ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    """Execute memory(action=put|list|forget) strictly scoped by adapter-supplied ToolContext."""
    store.ensure_initialized()
    if ctx.private:
        return _err("PRIVATE_SESSION", "memory operations are disabled in private/non-persisted sessions")
    if not ctx.host or not ctx.native_id or not ctx.project:
        return _err("UNBOUND_CONTEXT", "memory tool requires verified host, session, and project binding")

    action = str(args.get("action") or "").strip().lower()
    scope = str(args.get("scope") or "").strip().lower()
    if action not in ("put", "list", "forget"):
        return _err("INVALID_ACTION", f"unsupported action: {action!r} (allowed: put, list, forget)")

    if action == "list":
        # Allow live sync first so actor_id is known in group chat if needed
        effective_actor = ctx.actor_id
        if ctx.live_messages and ctx.chat_type == "group":
            with store.write_tx() as con:
                sess = store.get_or_create_session(
                    con,
                    host=ctx.host,
                    native_id=ctx.native_id,
                    project=ctx.project,
                    chat_type=ctx.chat_type,
                    chat_id=ctx.chat_id,
                    actor_id=ctx.actor_id,
                )
                _, _, latest_actor = sync_live_messages(
                    store,
                    con,
                    sid=sess["id"],
                    chat_type=sess["chat_type"],
                    chat_id=sess["chat_id"],
                    default_actor_id=effective_actor,
                    messages=list(ctx.live_messages),
                    turn_key=ctx.current_turn_key,
                )
                if latest_actor:
                    effective_actor = latest_actor

        scope_id, budget, err_msg = _scope_id_and_budget(store, ctx, scope, actor_override=effective_actor)
        if err_msg or scope_id is None:
            return _err("INVALID_SCOPE", err_msg or "invalid scope")

        with store.read_conn() as con:
            rows = con.execute(
                """
                SELECT m.key, m.value, m.rev, m.updated_ms, m.source_host, m.source_session, m.source_entry
                FROM memories m
                WHERE m.scope_id = ? AND m.value IS NOT NULL
                ORDER BY m.key ASC
                """,
                (scope_id,),
            ).fetchall()
            used = _calc_scope_chars(con, scope_id)
        items = [
            {
                "key": r["key"],
                "value": r["value"],
                "rev": r["rev"],
                "source": (
                    {"host": r["source_host"], "session": r["source_session"], "entry": r["source_entry"]}
                    if r["source_entry"]
                    else None
                ),
            }
            for r in rows
        ]
        return {"ok": True, "data": {"scope": scope, "items": items, "used_chars": used, "budget_chars": budget}}

    key = str(args.get("key") or "").strip()
    if not validate_memory_key(key):
        return _err("INVALID_KEY", "key must be lowercase dotted segments, e.g. package.manager or output.report_order")

    if "expected_rev" not in args or not isinstance(args.get("expected_rev"), int) or isinstance(args.get("expected_rev"), bool):
        return _err("INVALID_REV", "expected_rev must be an integer (0 when creating a new key)")
    expected_rev = int(args["expected_rev"])
    if expected_rev < 0:
        return _err("INVALID_REV", "expected_rev must be >= 0")

    if action == "forget":
        return _execute_forget(store, ctx, scope=scope, key=key, expected_rev=expected_rev)

    # action == "put"
    value = str(args.get("value") or "").strip()
    if not value:
        return _err("INVALID_VALUE", "value must be a non-empty string")
    if len(value) > 500:
        return _err("INVALID_VALUE", "single memory value must be <= 500 characters")
    if contains_secret(value):
        return _err("SECRET_REJECTED", "refusing to store credentials or secrets in memory")

    evidence = args.get("evidence")
    if not isinstance(evidence, dict) or (not evidence.get("quote") and not evidence.get("entry")):
        return _err("NO_EVIDENCE", "evidence with quote or entry from current session is required")

    ts = now_ms()
    with store.write_tx() as con:
        sess = store.get_or_create_session(
            con,
            host=ctx.host,
            native_id=ctx.native_id,
            project=ctx.project,
            chat_type=ctx.chat_type,
            chat_id=ctx.chat_id,
            actor_id=ctx.actor_id,
        )
        if sess["purged"]:
            return _err("SESSION_PURGED", "cannot write memory from a purged session")
        sid = sess["id"]

        latest_actor = ctx.actor_id or sess["actor_id"]
        if ctx.live_messages:
            _, _, synced_actor = sync_live_messages(
                store,
                con,
                sid=sid,
                chat_type=sess["chat_type"],
                chat_id=sess["chat_id"],
                default_actor_id=latest_actor,
                messages=list(ctx.live_messages),
                turn_key=ctx.current_turn_key,
            )
            if synced_actor:
                latest_actor = synced_actor

        # Verify evidence FIRST before constructing user scope so actor comes from the verified source message!
        ev_row = verify_evidence_in_session(
            con,
            sid=sid,
            scope=scope,
            evidence=evidence,
            required_actor_id=None if ctx.chat_type == "group" else (latest_actor or None),
        )
        if ev_row is None:
            return _err(
                "NO_EVIDENCE",
                "could not verify evidence quote/entry in current trusted session branch",
            )

        ev_actor = ev_row["sender_id"] if scope == "user" else latest_actor
        scope_id, budget, err_msg = _scope_id_and_budget(store, ctx, scope, actor_override=ev_actor)
        if err_msg or scope_id is None:
            return _err("INVALID_SCOPE", err_msg or "invalid scope")

        cur = con.execute(
            "SELECT value, rev, source_id, source_host, source_session, source_entry FROM memories WHERE scope_id = ? AND key = ?",
            (scope_id, key),
        ).fetchone()

        if cur is None:
            if expected_rev != 0:
                return _err("CONFLICT", f"key {key!r} does not exist (expected_rev={expected_rev}); re-read with memory(list)", current_rev=0)
            new_chars = _calc_scope_chars(con, scope_id, replace_key=key, new_value=value)
            if new_chars > budget:
                return _err("CAPACITY", f"scope {scope} budget exceeded ({new_chars}/{budget} chars); consolidate existing entries")
            con.execute(
                """
                INSERT INTO memories(scope_id, key, value, rev, source_id, source_host, source_session, source_entry, updated_ms)
                VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?)
                """,
                (scope_id, key, value, ev_row["id"], ctx.host, ctx.native_id, ev_row["entry"], ts),
            )
            status = "created"
            new_rev = 1
        else:
            cur_rev = int(cur["rev"])
            cur_val = cur["value"]
            if cur_val == value and (expected_rev == cur_rev or expected_rev == 0):
                # Idempotent duplicate put does not bump rev
                return {
                    "ok": True,
                    "data": {
                        "status": "unchanged",
                        "key": key,
                        "rev": cur_rev,
                        "source": {
                            "host": cur["source_host"] or ctx.host,
                            "session": cur["source_session"] or ctx.native_id,
                            "entry": cur["source_entry"] or ev_row["entry"],
                        },
                    },
                }
            if expected_rev != cur_rev:
                return _err(
                    "CONFLICT",
                    f"version mismatch for key {key!r}: expected_rev={expected_rev}, current_rev={cur_rev}; call memory(action='list', scope='{scope}') and retry",
                    current_rev=cur_rev,
                    current_value=cur_val,
                )
            new_chars = _calc_scope_chars(con, scope_id, replace_key=key, new_value=value)
            if new_chars > budget:
                return _err("CAPACITY", f"scope {scope} budget exceeded ({new_chars}/{budget} chars); consolidate existing entries")
            new_rev = cur_rev + 1
            con.execute(
                """
                UPDATE memories
                SET value = ?, rev = ?, source_id = ?, source_host = ?, source_session = ?, source_entry = ?, updated_ms = ?
                WHERE scope_id = ? AND key = ? AND rev = ?
                """,
                (value, new_rev, ev_row["id"], ctx.host, ctx.native_id, ev_row["entry"], ts, scope_id, key, cur_rev),
            )
            status = "updated"

    store.log_metric("memory_put", host=ctx.host, scope=scope, key=key, status=status, rev=new_rev)
    return {
        "ok": True,
        "data": {
            "status": status,
            "key": key,
            "rev": new_rev,
            "source": {"host": ctx.host, "session": ctx.native_id, "entry": ev_row["entry"]},
        },
    }


def _execute_forget(store: MemoryStore, ctx: ToolContext, *, scope: str, key: str, expected_rev: int) -> dict[str, Any]:
    effective_actor = ctx.actor_id
    ts = now_ms()
    with store.write_tx() as con:
        if ctx.live_messages and ctx.chat_type == "group":
            sess = store.get_or_create_session(
                con,
                host=ctx.host,
                native_id=ctx.native_id,
                project=ctx.project,
                chat_type=ctx.chat_type,
                chat_id=ctx.chat_id,
                actor_id=ctx.actor_id,
            )
            _, _, latest_actor = sync_live_messages(
                store,
                con,
                sid=sess["id"],
                chat_type=sess["chat_type"],
                chat_id=sess["chat_id"],
                default_actor_id=effective_actor,
                messages=list(ctx.live_messages),
                turn_key=ctx.current_turn_key,
            )
            if latest_actor:
                effective_actor = latest_actor

        scope_id, _, err_msg = _scope_id_and_budget(store, ctx, scope, actor_override=effective_actor)
        if err_msg or scope_id is None:
            return _err("INVALID_SCOPE", err_msg or "invalid scope")

        cur = con.execute(
            "SELECT value, rev FROM memories WHERE scope_id = ? AND key = ?",
            (scope_id, key),
        ).fetchone()
        if cur is None:
            return _err("NOT_FOUND", f"key {key!r} does not exist in scope {scope}")
        cur_rev = int(cur["rev"])
        if cur["value"] is None:
            return {"ok": True, "data": {"status": "already_forgotten", "key": key, "rev": cur_rev}}
        if expected_rev != cur_rev:
            return _err(
                "CONFLICT",
                f"version mismatch for forget {key!r}: expected_rev={expected_rev}, current_rev={cur_rev}",
                current_rev=cur_rev,
            )
        new_rev = cur_rev + 1
        con.execute(
            "UPDATE memories SET value = NULL, rev = ?, source_id = NULL, updated_ms = ? WHERE scope_id = ? AND key = ? AND rev = ?",
            (new_rev, ts, scope_id, key, cur_rev),
        )

    store.log_metric("memory_forget", host=ctx.host, scope=scope, key=key, rev=new_rev)
    return {"ok": True, "data": {"status": "forgotten", "key": key, "rev": new_rev}}


def _visibility_filter_sql(ctx: ToolContext) -> tuple[str, list[Any]]:
    """Enforce project isolation AND prevent private P2P/local chats from leaking into multi-user groups."""
    if ctx.chat_type == "group":
        # Group sessions may ONLY search their own group chat or explicitly shared sessions in this project
        return (
            "s.project = ? AND s.purged = 0 AND (s.visibility = 'shared' OR (s.visibility = 'group' AND s.chat_id = ?))",
            [ctx.project, ctx.chat_id],
        )
    # Local / P2P actor may search shared, group, and their own private_actor sessions within this project
    return (
        "s.project = ? AND s.purged = 0 AND (s.visibility IN ('shared', 'group') OR (s.visibility = 'private_actor' AND s.actor_id = ?))",
        [ctx.project, ctx.actor_id],
    )


def execute_session_search(store: MemoryStore, ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    """Execute session_search(query=...) or session_search(host=..., session=..., around_entry=..., window=...)."""
    store.ensure_initialized()
    if not ctx.project:
        return _err("UNBOUND_CONTEXT", "session_search requires verified project binding")

    cfg = store.cfg
    max_chars = cfg.search.max_snippet_chars

    around_entry = str(args.get("around_entry") or "").strip()
    if around_entry:
        target_host = str(args.get("host") or "").strip()
        target_session = str(args.get("session") or "").strip()
        if not target_host or not target_session:
            return _err("INVALID_ARGS", "around_entry mode requires host and session")
        window = int(args.get("window") if args.get("window") is not None else 2)
        window = max(0, min(cfg.search.max_window, window))

        vis_sql, vis_params = _visibility_filter_sql(ctx)
        with store.read_conn() as con:
            sess = con.execute(
                f"SELECT s.id, s.host, s.native_id FROM sessions s WHERE {vis_sql} AND s.host = ? AND s.native_id = ?",
                [*vis_params, target_host, target_session],
            ).fetchone()
            if sess is None:
                return {"ok": True, "data": {"hits": []}}
            anchor = con.execute(
                "SELECT id FROM messages WHERE sid = ? AND entry = ?",
                (sess["id"], around_entry),
            ).fetchone()
            if anchor is None:
                return {"ok": True, "data": {"hits": []}}

            before = con.execute(
                "SELECT * FROM messages WHERE sid = ? AND id < ? ORDER BY id DESC LIMIT ?",
                (sess["id"], anchor["id"], window),
            ).fetchall()
            center = con.execute("SELECT * FROM messages WHERE id = ?", (anchor["id"],)).fetchall()
            after = con.execute(
                "SELECT * FROM messages WHERE sid = ? AND id > ? ORDER BY id ASC LIMIT ?",
                (sess["id"], anchor["id"], window),
            ).fetchall()

        ordered = list(reversed(before)) + list(center) + list(after)
        hits = [_format_hit(sess["host"], sess["native_id"], r, max_chars=max_chars) for r in ordered]
        return {"ok": True, "data": {"hits": hits}}

    query = str(args.get("query") or "").strip()
    if not query:
        return _err("INVALID_ARGS", "provide either query or (host, session, around_entry)")
    limit = int(args.get("limit") if args.get("limit") is not None else cfg.search.limit)
    limit = max(1, min(cfg.search.limit, limit))

    vis_sql, vis_params = _visibility_filter_sql(ctx)
    compact_q = "".join(query.split())

    with store.read_conn() as con:
        if len(compact_q) < 3:
            # Trigram tokenizer needs >=3 chars; fall back to project-scoped instr()
            rows = con.execute(
                f"""
                SELECT s.host, s.native_id, m.entry, m.role, m.sender_name, m.body, m.ts_ms
                FROM messages m
                JOIN sessions s ON s.id = m.sid
                WHERE {vis_sql} AND instr(lower(m.body), lower(?)) > 0
                ORDER BY m.id DESC
                LIMIT ?
                """,
                [*vis_params, query, limit],
            ).fetchall()
            hits = [_format_hit(r["host"], r["native_id"], r, max_chars=max_chars, query=query) for r in rows]
        else:
            # Escape double quotes so user input is always a literal FTS5 phrase, never arbitrary syntax
            fts_literal = '"' + query.replace('"', '""') + '"'
            rows = con.execute(
                f"""
                SELECT s.host, s.native_id, m.entry, m.role, m.sender_name, m.body, m.ts_ms,
                       snippet(history_fts, 0, '[', ']', '…', 24) AS fts_snippet
                FROM history_fts
                JOIN messages m ON m.id = history_fts.rowid
                JOIN sessions s ON s.id = m.sid
                WHERE history_fts MATCH ? AND {vis_sql}
                ORDER BY bm25(history_fts), m.id DESC
                LIMIT ?
                """,
                [fts_literal, *vis_params, limit],
            ).fetchall()
            hits = [
                {
                    "host": r["host"],
                    "session": r["native_id"],
                    "entry": r["entry"],
                    "role": r["role"],
                    "sender": r["sender_name"] or r["role"],
                    "ts_ms": r["ts_ms"],
                    "snippet": (r["fts_snippet"] or r["body"])[:max_chars],
                }
                for r in rows
            ]

    return {"ok": True, "data": {"hits": hits}}


def _format_hit(host: str, session: str, row: sqlite3.Row, *, max_chars: int, query: str = "") -> dict[str, Any]:
    body = str(row["body"] or "")
    if query:
        idx = body.lower().find(query.lower())
        if idx >= 0 and len(body) > max_chars:
            start = max(0, idx - max_chars // 3)
            snippet = ("…" if start > 0 else "") + body[start : start + max_chars]
        else:
            snippet = body[:max_chars]
    else:
        snippet = body[:max_chars]
    return {
        "host": host,
        "session": session,
        "entry": row["entry"],
        "role": row["role"],
        "sender": row["sender_name"] or row["role"],
        "ts_ms": row["ts_ms"],
        "snippet": snippet,
    }
