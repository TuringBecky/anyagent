"""Read-only human-auditable Markdown / JSON export derived directly from SQLite."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from .policy import resolve_effective_channel_state
from .project import make_chat_scope, make_context_scope, make_project_scope, make_user_scope
from .store import MemoryStore, now_ms


def _fmt_ts(ms: int) -> str:
    try:
        return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    except Exception:
        return str(ms)


def export_memory_view(
    store: MemoryStore,
    *,
    project: str,
    chat_type: str = "local",
    chat_id: str = "",
    context_id: str = "",
    actor_id: str = "owner",
    fmt: str = "markdown",
    since_days: int = 0,
    include_history: bool = True,
) -> dict[str, Any]:
    """Generate a read-only derived Markdown or JSON view of active memories, revision lineage, and optional recent events."""
    store.ensure_initialized()
    cfg = store.cfg
    with store.read_conn() as _rcon:
        eff_ctx, _muted = resolve_effective_channel_state(
            _rcon,
            cfg,
            project=project,
            chat_id=chat_id,
            explicit_context_id=context_id,
        )

    scopes: list[tuple[str, str]] = []
    if chat_type != "group" and actor_id:
        scopes.append((f"USER ({actor_id})", make_user_scope(actor_id)))
    scopes.append(("PROJECT", make_project_scope(project)))
    if eff_ctx:
        scopes.append((f"CONTEXT ({eff_ctx})", make_context_scope(project, eff_ctx)))
    elif chat_type != "group":
        # In local admin view with no specific context filter, include all contexts in this project
        with store.read_conn() as con:
            c_rows = con.execute(
                "SELECT DISTINCT scope_id FROM memories WHERE scope_id LIKE ? ORDER BY scope_id",
                (f"ctx:{project}:%",),
            ).fetchall()
            for r in c_rows:
                cname = r["scope_id"][len(f"ctx:{project}:") :]
                scopes.append((f"CONTEXT ({cname})", r["scope_id"]))
    if chat_id:
        scopes.append((f"CHAT ({chat_id})", make_chat_scope(project, chat_id)))

    active_by_scope: dict[str, list[dict[str, Any]]] = {}
    history_rows: list[dict[str, Any]] = []
    recent_events: list[dict[str, Any]] = []

    with store.read_conn() as con:
        scope_ids = [sid for _, sid in scopes]
        for label, sid in scopes:
            rows = con.execute(
                """
                SELECT key, value, rev, source_host, source_session, source_entry, source_url, updated_ms
                FROM memories
                WHERE scope_id = ? AND value IS NOT NULL
                ORDER BY key ASC
                """,
                (sid,),
            ).fetchall()
            if rows:
                active_by_scope[label] = [dict(r) for r in rows]

        if include_history and scope_ids:
            ph = ",".join("?" for _ in scope_ids)
            h_rows = con.execute(
                f"""
                SELECT scope_id, key, rev, value, status, source_host, source_session, source_entry, source_url, updated_ms
                FROM memory_history
                WHERE scope_id IN ({ph}) AND status != 'active'
                ORDER BY updated_ms DESC, rev DESC
                LIMIT 50
                """,
                scope_ids,
            ).fetchall()
            history_rows = [dict(r) for r in h_rows]

        if since_days > 0:
            cutoff_ms = now_ms() - since_days * 86400 * 1000
            if chat_type == "group":
                if eff_ctx:
                    vis_sql = "s.project = ? AND s.purged = 0 AND (s.visibility = 'shared' OR (s.visibility = 'context' AND s.context_id = ?) OR (s.visibility = 'group' AND s.chat_id = ?))"
                    vis_params: list[Any] = [project, eff_ctx, chat_id]
                else:
                    vis_sql = "s.project = ? AND s.purged = 0 AND (s.visibility = 'shared' OR (s.visibility = 'group' AND s.chat_id = ?))"
                    vis_params = [project, chat_id]
            else:
                vis_sql = "s.project = ? AND s.purged = 0 AND (s.visibility IN ('shared', 'group', 'context') OR (s.visibility = 'private_actor' AND s.actor_id = ?))"
                vis_params = [project, actor_id]
                if eff_ctx:
                    vis_sql += " AND s.context_id = ?"
                    vis_params.append(eff_ctx)

            e_rows = con.execute(
                f"""
                SELECT s.host, s.native_id, s.context_id, m.entry, m.role, m.sender_name, m.body, m.source_url, m.ts_ms
                FROM messages m
                JOIN sessions s ON s.id = m.sid
                WHERE {vis_sql} AND m.ts_ms >= ?
                ORDER BY m.ts_ms DESC
                LIMIT 100
                """,
                [*vis_params, cutoff_ms],
            ).fetchall()
            recent_events = [dict(r) for r in e_rows]

    data = {
        "project": project,
        "context_id": eff_ctx,
        "chat_type": chat_type,
        "generated_at": _fmt_ts(now_ms()),
        "active": active_by_scope,
        "history": history_rows,
        "recent_events": recent_events,
    }

    if fmt == "json":
        return {"ok": True, "data": data}

    lines: list[str] = [
        f"# btw-memory Export ({eff_ctx or project})",
        "",
        f"> Generated (read-only derived view from SQLite): {data['generated_at']}",
        "",
    ]

    lines.append("## Active Memories")
    if not active_by_scope:
        lines.append("- *(none)*")
    else:
        for label, items in active_by_scope.items():
            lines.append(f"\n### {label}")
            for it in items:
                cite = _format_citation(it)
                lines.append(f"- `{it['key']}` (rev={it['rev']}): {it['value']} — {cite}")

    if include_history:
        lines.append("\n## Revision History (Superseded / Forgotten)")
        if not history_rows:
            lines.append("- *(none)*")
        else:
            for h in history_rows:
                tag = h["status"]
                val = f"~~{h['value']}~~" if h["value"] else "*(forgotten)*"
                cite = _format_citation(h)
                lines.append(f"- `[{tag}]` `{h['key']}` (rev={h['rev']}): {val} — {cite}")

    if since_days > 0:
        lines.append(f"\n## Recent Events (Last {since_days} Days)")
        if not recent_events:
            lines.append("- *(none)*")
        else:
            for ev in recent_events:
                who = ev["sender_name"] or ev["role"]
                body = str(ev["body"]).replace("\n", " ")[:240]
                link = f" ([source]({ev['source_url']}))" if ev.get("source_url") else ""
                ctx_tag = f" `[{ev['context_id']}]`" if ev.get("context_id") else ""
                lines.append(f"- **{_fmt_ts(int(ev['ts_ms']))}**{ctx_tag} `{ev['host']}:{ev['entry']}` ({who}): {body}{link}")

    return {"ok": True, "data": {**data, "markdown": "\n".join(lines) + "\n"}}


def _format_citation(row: dict[str, Any]) -> str:
    ts = _fmt_ts(int(row["updated_ms"]))
    ref = f"{row.get('source_host') or '?'}:{row.get('source_entry') or '?'}"
    url = str(row.get("source_url") or "").strip()
    if url:
        return f"[{ts} · {ref}]({url})"
    return f"{ts} · `{ref}`"
