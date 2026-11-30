"""Core memory (put/list/forget/history) and session_search tools with strict scope/evidence/rev/policy enforcement."""

from __future__ import annotations

from dataclasses import dataclass
import sqlite3
from typing import Any

from .evidence import validate_memory_key, verify_evidence_in_session
from .ingest import sync_live_messages
from .policy import (
    add_policy_rule,
    authorize_admin_actor,
    bind_channel_context,
    check_effective_content_policy,
    get_dynamic_privacy_rules,
    is_group_project_write_isolated,
    list_registered_contexts,
    remove_policy_rule,
    resolve_effective_channel_state,
    set_channel_mute,
    unbind_channel_context,
    verify_live_human_evidence,
)
from .project import (
    make_chat_scope,
    make_context_scope,
    make_project_scope,
    make_user_scope,
)
from .store import MemoryStore, now_ms


@dataclass(frozen=True)
class ToolContext:
    host: str
    native_id: str
    project: str
    chat_type: str = "local"  # "local" | "p2p" | "group"
    chat_id: str = ""
    context_id: str = ""
    actor_id: str = "owner"
    private: bool = False
    live_messages: tuple[dict[str, Any], ...] = ()
    current_turn_key: str | None = None


def _err(code: str, message: str, **extra: Any) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    err.update(extra)
    return {"ok": False, "error": err}


def _effective_channel_state(store: MemoryStore, con: sqlite3.Connection | None, ctx: ToolContext) -> tuple[str, bool]:
    return resolve_effective_channel_state(
        con,
        store.cfg,
        project=ctx.project,
        chat_id=ctx.chat_id,
        explicit_context_id=ctx.context_id,
    )


def _scope_id_and_budget(
    store: MemoryStore,
    ctx: ToolContext,
    scope: str,
    *,
    con: sqlite3.Connection | None = None,
    actor_override: str = "",
) -> tuple[str | None, int, str | None]:
    cfg = store.cfg
    if scope == "user":
        effective_actor = actor_override or ctx.actor_id
        if not effective_actor or effective_actor.startswith("app:"):
            return None, 0, "cannot determine authentic human actor for user scope"
        return make_user_scope(effective_actor), cfg.budgets.user_chars, None
    if scope == "project":
        return make_project_scope(ctx.project), cfg.budgets.project_chars, None
    if scope == "context":
        cid, _muted = _effective_channel_state(store, con, ctx)
        if not cid:
            return None, 0, "context scope requires a channel binding (say 'bind this chat to <context>' or configure [contexts.channels])"
        return make_context_scope(ctx.project, cid), cfg.budgets.context_chars, None
    if scope == "chat":
        if ctx.chat_type != "group" or not ctx.chat_id:
            return None, 0, "chat scope is only available inside a group chat session"
        return make_chat_scope(ctx.project, ctx.chat_id), cfg.budgets.chat_chars, None
    return None, 0, f"invalid scope: {scope!r} (allowed: user, project, context, chat)"


def _calc_scope_chars(
    con: sqlite3.Connection,
    scope_id: str,
    *,
    replace_key: str | None = None,
    new_value: str | None = None,
) -> int:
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


def _sync_actor_if_needed(store: MemoryStore, ctx: ToolContext) -> str:
    effective_actor = ctx.actor_id
    if ctx.live_messages and ctx.chat_type == "group":
        with store.write_tx() as con:
            eff_ctx, is_muted = _effective_channel_state(store, con, ctx)
            if is_muted:
                return effective_actor
            sess = store.get_or_create_session(
                con,
                host=ctx.host,
                native_id=ctx.native_id,
                project=ctx.project,
                chat_type=ctx.chat_type,
                chat_id=ctx.chat_id,
                context_id=eff_ctx,
                actor_id=ctx.actor_id,
            )
            _, _, latest_actor = sync_live_messages(
                store,
                con,
                sid=sess["id"],
                project=ctx.project,
                chat_type=sess["chat_type"],
                chat_id=sess["chat_id"],
                default_actor_id=effective_actor,
                messages=list(ctx.live_messages),
                turn_key=ctx.current_turn_key,
            )
            if latest_actor:
                effective_actor = latest_actor
    return effective_actor


def execute_memory_tool(store: MemoryStore, ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    """Execute memory(action=put|list|forget|history) strictly scoped by adapter-supplied ToolContext."""
    store.ensure_initialized()
    if ctx.private:
        return _err("PRIVATE_SESSION", "memory operations are disabled in private/non-persisted sessions")
    if not ctx.host or not ctx.native_id or not ctx.project:
        return _err("UNBOUND_CONTEXT", "memory tool requires verified host, session, and project binding")

    action = str(args.get("action") or "").strip().lower()
    scope = str(args.get("scope") or "").strip().lower()
    if action not in ("put", "list", "forget", "history"):
        return _err("INVALID_ACTION", f"unsupported action: {action!r} (allowed: put, list, forget, history)")

    if action == "list":
        effective_actor = _sync_actor_if_needed(store, ctx)
        with store.read_conn() as con:
            scope_id, budget, err_msg = _scope_id_and_budget(store, ctx, scope, con=con, actor_override=effective_actor)
            if err_msg or scope_id is None:
                return _err("INVALID_SCOPE", err_msg or "invalid scope")
            rows = con.execute(
                """
                SELECT m.key, m.value, m.rev, m.updated_ms, m.source_host, m.source_session, m.source_entry, m.source_url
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
                    {
                        "host": r["source_host"],
                        "session": r["source_session"],
                        "entry": r["source_entry"],
                        **({"url": r["source_url"]} if r["source_url"] else {}),
                    }
                    if r["source_entry"]
                    else None
                ),
            }
            for r in rows
        ]
        return {"ok": True, "data": {"scope": scope, "items": items, "used_chars": used, "budget_chars": budget}}

    if action == "history":
        effective_actor = _sync_actor_if_needed(store, ctx)
        key_filter = str(args.get("key") or "").strip()
        limit = int(args.get("limit") if args.get("limit") is not None else 20)
        limit = max(1, min(50, limit))
        with store.read_conn() as con:
            scope_id, _, err_msg = _scope_id_and_budget(store, ctx, scope, con=con, actor_override=effective_actor)
            if err_msg or scope_id is None:
                return _err("INVALID_SCOPE", err_msg or "invalid scope")
            if key_filter:
                rows = con.execute(
                    """
                    SELECT key, rev, value, status, source_host, source_session, source_entry, source_url, updated_ms
                    FROM memory_history
                    WHERE scope_id = ? AND key = ?
                    ORDER BY rev DESC
                    LIMIT ?
                    """,
                    (scope_id, key_filter, limit),
                ).fetchall()
            else:
                rows = con.execute(
                    """
                    SELECT key, rev, value, status, source_host, source_session, source_entry, source_url, updated_ms
                    FROM memory_history
                    WHERE scope_id = ?
                    ORDER BY updated_ms DESC, rev DESC
                    LIMIT ?
                    """,
                    (scope_id, limit),
                ).fetchall()
        history = [
            {
                "key": r["key"],
                "rev": int(r["rev"]),
                "value": r["value"],
                "status": r["status"],
                "updated_ms": int(r["updated_ms"]),
                "source": (
                    {
                        "host": r["source_host"],
                        "session": r["source_session"],
                        "entry": r["source_entry"],
                        **({"url": r["source_url"]} if r["source_url"] else {}),
                    }
                    if r["source_entry"]
                    else None
                ),
            }
            for r in rows
        ]
        return {"ok": True, "data": {"scope": scope, "history": history}}

    with store.read_conn() as rcon:
        eff_ctx_chk, is_muted_chk = _effective_channel_state(store, rcon, ctx)
        if is_muted_chk and ctx.chat_type == "group":
            return _err("CHANNEL_MUTED", "memory writes are paused in this muted channel; ask an admin to unmute first")
        if is_group_project_write_isolated(rcon, store.cfg, ctx.project) and ctx.chat_type == "group" and scope == "project":
            hint = "scope='context'" if eff_ctx_chk else "scope='chat'"
            return _err(
                "SCOPE_RESTRICTED",
                f"group sessions are restricted from writing workspace-wide scope='project'; use {hint} or scope='user' instead",
            )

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

    evidence = args.get("evidence")
    if not isinstance(evidence, dict) or (not evidence.get("quote") and not evidence.get("entry")):
        return _err("NO_EVIDENCE", "evidence with quote or entry from current session is required")

    ts = now_ms()
    with store.write_tx() as con:
        allowed, reject_code = check_effective_content_policy(value, store.cfg, con, ctx.project)
        if not allowed:
            msg = (
                "refusing to store credentials or secrets in memory"
                if reject_code == "SECRET_REJECTED"
                else "refusing to store content matching privacy deny policy"
            )
            return _err(reject_code, msg)

        eff_ctx, is_muted = _effective_channel_state(store, con, ctx)
        if is_muted and ctx.chat_type == "group":
            return _err("CHANNEL_MUTED", "memory writes are paused in this muted channel")

        sess = store.get_or_create_session(
            con,
            host=ctx.host,
            native_id=ctx.native_id,
            project=ctx.project,
            chat_type=ctx.chat_type,
            chat_id=ctx.chat_id,
            context_id=eff_ctx,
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
                project=ctx.project,
                chat_type=sess["chat_type"],
                chat_id=sess["chat_id"],
                default_actor_id=latest_actor,
                messages=list(ctx.live_messages),
                turn_key=ctx.current_turn_key,
            )
            if synced_actor:
                latest_actor = synced_actor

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
        scope_id, budget, err_msg = _scope_id_and_budget(store, ctx, scope, con=con, actor_override=ev_actor)
        if err_msg or scope_id is None:
            return _err("INVALID_SCOPE", err_msg or "invalid scope")

        ev_url = str(ev_row["source_url"] or "")
        cur = con.execute(
            "SELECT value, rev, source_id, source_host, source_session, source_entry, source_url FROM memories WHERE scope_id = ? AND key = ?",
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
                INSERT INTO memories(scope_id, key, value, rev, source_id, source_host, source_session, source_entry, source_url, updated_ms)
                VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?, ?)
                """,
                (scope_id, key, value, ev_row["id"], ctx.host, ctx.native_id, ev_row["entry"], ev_url, ts),
            )
            store.record_memory_history(
                con,
                scope_id=scope_id,
                key=key,
                rev=1,
                value=value,
                status="active",
                source_id=ev_row["id"],
                source_host=ctx.host,
                source_session=ctx.native_id,
                source_entry=ev_row["entry"],
                source_url=ev_url,
                updated_ms=ts,
            )
            status = "created"
            new_rev = 1
        else:
            cur_rev = int(cur["rev"])
            cur_val = cur["value"]
            if cur_val == value and (expected_rev == cur_rev or expected_rev == 0):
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
                            **({"url": cur["source_url"]} if cur["source_url"] else {}),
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
                SET value = ?, rev = ?, source_id = ?, source_host = ?, source_session = ?, source_entry = ?, source_url = ?, updated_ms = ?
                WHERE scope_id = ? AND key = ? AND rev = ?
                """,
                (value, new_rev, ev_row["id"], ctx.host, ctx.native_id, ev_row["entry"], ev_url, ts, scope_id, key, cur_rev),
            )
            store.record_memory_history(
                con,
                scope_id=scope_id,
                key=key,
                rev=new_rev,
                value=value,
                status="active",
                source_id=ev_row["id"],
                source_host=ctx.host,
                source_session=ctx.native_id,
                source_entry=ev_row["entry"],
                source_url=ev_url,
                updated_ms=ts,
            )
            status = "updated"

    store.log_metric("memory_put", host=ctx.host, scope=scope, key=key, status=status, rev=new_rev)
    src_obj: dict[str, Any] = {"host": ctx.host, "session": ctx.native_id, "entry": ev_row["entry"]}
    if ev_url:
        src_obj["url"] = ev_url
    return {
        "ok": True,
        "data": {
            "status": status,
            "key": key,
            "rev": new_rev,
            "source": src_obj,
        },
    }


def _execute_forget(store: MemoryStore, ctx: ToolContext, *, scope: str, key: str, expected_rev: int) -> dict[str, Any]:
    effective_actor = _sync_actor_if_needed(store, ctx)
    ts = now_ms()
    with store.write_tx() as con:
        scope_id, _, err_msg = _scope_id_and_budget(store, ctx, scope, con=con, actor_override=effective_actor)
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
            "UPDATE memories SET value = NULL, rev = ?, source_id = NULL, source_url = NULL, updated_ms = ? WHERE scope_id = ? AND key = ? AND rev = ?",
            (new_rev, ts, scope_id, key, cur_rev),
        )
        store.record_memory_history(
            con,
            scope_id=scope_id,
            key=key,
            rev=new_rev,
            value=None,
            status="forgotten",
            source_id=None,
            source_host=ctx.host,
            source_session=ctx.native_id,
            source_entry="explicit_forget",
            source_url="",
            updated_ms=ts,
        )

    store.log_metric("memory_forget", host=ctx.host, scope=scope, key=key, rev=new_rev)
    return {"ok": True, "data": {"status": "forgotten", "key": key, "rev": new_rev}}


def _visibility_filter_sql(
    store: MemoryStore,
    con: sqlite3.Connection,
    ctx: ToolContext,
    *,
    context_filter: str = "",
) -> tuple[str, list[Any]]:
    """Enforce project + logical context isolation and prevent private DM leakage into group chats."""
    eff_ctx, _muted = _effective_channel_state(store, con, ctx)
    if ctx.chat_type == "group":
        if eff_ctx:
            return (
                "s.project = ? AND s.purged = 0 AND ("
                "s.visibility = 'shared' "
                "OR (s.visibility = 'context' AND s.context_id = ?) "
                "OR (s.visibility = 'group' AND s.chat_id = ?)"
                ")",
                [ctx.project, eff_ctx, ctx.chat_id],
            )
        return (
            "s.project = ? AND s.purged = 0 AND (s.visibility = 'shared' OR (s.visibility = 'group' AND s.chat_id = ?))",
            [ctx.project, ctx.chat_id],
        )

    sql = (
        "s.project = ? AND s.purged = 0 AND ("
        "s.visibility IN ('shared', 'group', 'context') "
        "OR (s.visibility = 'private_actor' AND s.actor_id = ?)"
        ")"
    )
    params: list[Any] = [ctx.project, ctx.actor_id]
    target_ctx = context_filter.strip() or eff_ctx
    if target_ctx:
        sql += " AND s.context_id = ?"
        params.append(target_ctx)
    return sql, params


def execute_session_search(store: MemoryStore, ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    """Execute session_search(query=...) or session_search(host=..., session=..., around_entry=..., window=...)."""
    store.ensure_initialized()
    if not ctx.project:
        return _err("UNBOUND_CONTEXT", "session_search requires verified project binding")

    cfg = store.cfg
    max_chars = cfg.search.max_snippet_chars
    context_filter = str(args.get("context_id") or "").strip() if ctx.chat_type != "group" else ""

    around_entry = str(args.get("around_entry") or "").strip()
    if around_entry:
        target_host = str(args.get("host") or "").strip()
        target_session = str(args.get("session") or "").strip()
        if not target_host or not target_session:
            return _err("INVALID_ARGS", "around_entry mode requires host and session")
        window = int(args.get("window") if args.get("window") is not None else 2)
        window = max(0, min(cfg.search.max_window, window))

        with store.read_conn() as con:
            vis_sql, vis_params = _visibility_filter_sql(store, con, ctx, context_filter=context_filter)
            sess = con.execute(
                f"SELECT s.id, s.host, s.native_id, s.context_id FROM sessions s WHERE {vis_sql} AND s.host = ? AND s.native_id = ?",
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
        hits = [_format_hit(sess["host"], sess["native_id"], r, max_chars=max_chars, context_id=sess["context_id"]) for r in ordered]
        return {"ok": True, "data": {"hits": hits}}

    query = str(args.get("query") or "").strip()
    if not query:
        return _err("INVALID_ARGS", "provide either query or (host, session, around_entry)")
    limit = int(args.get("limit") if args.get("limit") is not None else cfg.search.limit)
    limit = max(1, min(cfg.search.limit, limit))

    compact_q = "".join(query.split())

    with store.read_conn() as con:
        vis_sql, vis_params = _visibility_filter_sql(store, con, ctx, context_filter=context_filter)
        if len(compact_q) < 3:
            rows = con.execute(
                f"""
                SELECT s.host, s.native_id, s.context_id, m.entry, m.role, m.sender_name, m.body, m.source_url, m.ts_ms
                FROM messages m
                JOIN sessions s ON s.id = m.sid
                WHERE {vis_sql} AND instr(lower(m.body), lower(?)) > 0
                ORDER BY m.id DESC
                LIMIT ?
                """,
                [*vis_params, query, limit],
            ).fetchall()
            hits = [_format_hit(r["host"], r["native_id"], r, max_chars=max_chars, query=query, context_id=r["context_id"]) for r in rows]
        else:
            fts_literal = '"' + query.replace('"', '""') + '"'
            rows = con.execute(
                f"""
                SELECT s.host, s.native_id, s.context_id, m.entry, m.role, m.sender_name, m.body, m.source_url, m.ts_ms,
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
            hits = []
            for r in rows:
                item: dict[str, Any] = {
                    "host": r["host"],
                    "session": r["native_id"],
                    "entry": r["entry"],
                    "role": r["role"],
                    "sender": r["sender_name"] or r["role"],
                    "ts_ms": r["ts_ms"],
                    "snippet": (r["fts_snippet"] or r["body"])[:max_chars],
                }
                if r["source_url"]:
                    item["source_url"] = r["source_url"]
                if r["context_id"]:
                    item["context_id"] = r["context_id"]
                hits.append(item)

    return {"ok": True, "data": {"hits": hits}}


def execute_policy_tool(store: MemoryStore, ctx: ToolContext, args: dict[str, Any]) -> dict[str, Any]:
    """Conversational policy tool (`memory_policy`) with strict Owner/Admin auth and evidence verification."""
    store.ensure_initialized()
    if ctx.private:
        return _err("PRIVATE_SESSION", "policy operations are disabled in private/non-persisted sessions")
    if not ctx.host or not ctx.native_id or not ctx.project:
        return _err("UNBOUND_CONTEXT", "memory_policy requires verified host, session, and project binding")

    action = str(args.get("action") or "").strip().lower()
    allowed_actions = (
        "list_contexts",
        "bind_context",
        "unbind_context",
        "mute_channel",
        "unmute_channel",
        "add_deny",
        "remove_deny",
        "list_policies",
    )
    if action not in allowed_actions:
        return _err("INVALID_ACTION", f"unsupported policy action: {action!r} (allowed: {', '.join(allowed_actions)})")

    if action == "list_contexts":
        query = str(args.get("query") or "").strip()
        with store.read_conn() as con:
            contexts = list_registered_contexts(con, store.cfg, project=ctx.project, query=query)
        return {"ok": True, "data": {"contexts": contexts}}

    # Every mutating policy action & list_policies requires authentic Owner/Admin verification
    evidence = args.get("evidence")
    with store.write_tx() as con:
        actor_id = ctx.actor_id
        sender_type = "user"
        source_entry = ""
        session_sid = ""

        if ctx.chat_type == "local":
            actor_id = ctx.actor_id or store.cfg.identity.local_actor_id
            sender_type = "user"
            source_entry = str((evidence or {}).get("entry") or "local_cli") if isinstance(evidence, dict) else "local_cli"
            if ctx.host and ctx.native_id:
                srow = con.execute(
                    "SELECT id FROM sessions WHERE id = ?",
                    (store.make_sid(ctx.host, ctx.native_id, ctx.project),),
                ).fetchone()
                session_sid = str(srow["id"]) if srow else ""
        else:
            # In remote IM chats (group / P2P), require verified live human evidence to authenticate speaker
            if action == "list_policies" and not evidence and ctx.live_messages:
                # Use latest live user message to authenticate caller for read-only list_policies
                latest = next((m for m in reversed(ctx.live_messages) if isinstance(m, dict) and m.get("role") == "user"), None)
                live_ev = {"entry": latest.get("entry", ""), "quote": ""} if latest else None
            else:
                live_ev = evidence if isinstance(evidence, dict) else None

            verified = verify_live_human_evidence(
                store.cfg,
                ctx.live_messages,
                chat_type=ctx.chat_type,
                chat_id=ctx.chat_id,
                default_actor_id=ctx.actor_id,
                evidence=live_ev,
            )
            if verified is None:
                # Fallback: check already-persisted session messages if not muted
                sid_cand = store.make_sid(ctx.host, ctx.native_id, ctx.project)
                ev_row = verify_evidence_in_session(con, sid=sid_cand, scope="user", evidence=live_ev)
                if ev_row is None:
                    return _err(
                        "NO_EVIDENCE",
                        "policy change requires verified human quote/entry from the current conversation",
                    )
                source_entry = str(ev_row["entry"])
                actor_id = str(ev_row["sender_id"])
                sender_type = str(ev_row["sender_type"])
                session_sid = sid_cand
            else:
                source_entry, actor_id, sender_type = verified
                session_sid = store.make_sid(ctx.host, ctx.native_id, ctx.project)

        ok_auth, err_code, err_msg = authorize_admin_actor(
            con,
            store.cfg,
            project=ctx.project,
            chat_type=ctx.chat_type,
            actor_id=actor_id,
            sender_type=sender_type,
        )
        if not ok_auth:
            store.log_metric("policy_denied", host=ctx.host, action=action, reason=err_code)
            return _err(err_code, err_msg)

        # Resolve target chat_id: group sessions may ONLY modify their own authentic chat_id
        if ctx.chat_type == "group":
            target_chat_id = ctx.chat_id
        else:
            target_chat_id = str(args.get("chat_id") or ctx.chat_id or "").strip()

        if action == "list_policies":
            eff_ctx, is_muted = _effective_channel_state(store, con, ctx)
            dyn_kw, dyn_pat = get_dynamic_privacy_rules(con, ctx.project)
            return {
                "ok": True,
                "data": {
                    "chat_id": target_chat_id,
                    "context_id": eff_ctx,
                    "muted": is_muted,
                    "isolate_group_project_writes_mode": store.cfg.contexts.isolate_group_project_writes,
                    "isolate_group_project_writes_active": is_group_project_write_isolated(con, store.cfg, ctx.project),
                    "privacy_preset": store.cfg.privacy.preset,
                    "deny_keywords": sorted(set((*store.cfg.privacy.deny_keywords, *dyn_kw))),
                    "deny_patterns": sorted(set((*store.cfg.privacy.deny_patterns, *dyn_pat))),
                    "contexts": list_registered_contexts(con, store.cfg, project=ctx.project),
                },
            }

        if action == "bind_context":
            if ctx.chat_type == "group" and not target_chat_id:
                return _err("NO_CHAT_ID", "cannot bind context without an authentic group chat_id")
            raw_cid = str(args.get("context_id") or "").strip()
            if not raw_cid:
                return _err("INVALID_ARGS", "context_id is required for bind_context")
            display_name = str(args.get("display_name") or "").strip()
            aliases = args.get("aliases") if isinstance(args.get("aliases"), list) else []
            try:
                res_data = bind_channel_context(
                    store,
                    con,
                    project=ctx.project,
                    chat_id=target_chat_id,
                    context_id=raw_cid,
                    display_name=display_name,
                    aliases=[str(a) for a in aliases if str(a).strip()],
                    updated_by=actor_id,
                    source_entry=source_entry,
                    session_sid=session_sid,
                )
            except ValueError as exc:
                return _err("INVALID_ARGS", str(exc))
            store.log_metric("policy_bind_context", host=ctx.host, context_id=res_data["context_id"])
            return {"ok": True, "data": res_data}

        if action == "unbind_context":
            if not target_chat_id:
                return _err("NO_CHAT_ID", "chat_id is required for unbind_context")
            res_data = unbind_channel_context(
                con,
                project=ctx.project,
                chat_id=target_chat_id,
                updated_by=actor_id,
                source_entry=source_entry,
            )
            store.log_metric("policy_unbind_context", host=ctx.host)
            return {"ok": True, "data": res_data}

        if action in ("mute_channel", "unmute_channel"):
            if not target_chat_id:
                return _err("NO_CHAT_ID", "chat_id is required to mute or unmute a channel")
            want_mute = action == "mute_channel"
            res_data = set_channel_mute(
                con,
                project=ctx.project,
                chat_id=target_chat_id,
                muted=want_mute,
                updated_by=actor_id,
                source_entry=source_entry,
                cfg=store.cfg,
            )
            store.log_metric("policy_mute_channel", host=ctx.host, muted=want_mute)
            return {"ok": True, "data": res_data}

        if action in ("add_deny", "remove_deny"):
            kind = str(args.get("kind") or "deny_keyword").strip().lower()
            if kind not in ("deny_keyword", "deny_pattern"):
                return _err("INVALID_ARGS", "kind must be 'deny_keyword' or 'deny_pattern'")
            val = str(args.get("value") or "").strip()
            if not val:
                return _err("INVALID_ARGS", "value is required")
            try:
                if action == "add_deny":
                    res_data = add_policy_rule(
                        con,
                        project=ctx.project,
                        kind=kind,
                        value=val,
                        updated_by=actor_id,
                        source_entry=source_entry,
                    )
                else:
                    res_data = remove_policy_rule(con, project=ctx.project, kind=kind, value=val)
            except Exception as exc:
                return _err("INVALID_ARGS", str(exc))
            store.log_metric(f"policy_{action}", host=ctx.host, kind=kind)
            return {"ok": True, "data": res_data}

    return _err("INVALID_ACTION", f"unhandled policy action: {action}")


def _format_hit(
    host: str,
    session: str,
    row: sqlite3.Row,
    *,
    max_chars: int,
    query: str = "",
    context_id: str = "",
) -> dict[str, Any]:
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
    out: dict[str, Any] = {
        "host": host,
        "session": session,
        "entry": row["entry"],
        "role": row["role"],
        "sender": row["sender_name"] or row["role"],
        "ts_ms": row["ts_ms"],
        "snippet": snippet,
    }
    if row["source_url"]:
        out["source_url"] = row["source_url"]
    if context_id:
        out["context_id"] = context_id
    return out
