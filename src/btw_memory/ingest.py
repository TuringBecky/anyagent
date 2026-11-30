"""Session open, frozen snapshot rendering, atomic turn_settled ingest, and pending replay."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import time
from typing import Any

from .config import Config, ensure_home_dirs
from .evidence import contains_secret, parse_botmux_message, synthetic_entry_id
from .project import (
    ProjectResolutionError,
    make_chat_scope,
    make_project_scope,
    make_user_scope,
    resolve_project_root,
)
from .store import MemoryStore, now_ms


def build_resident_instructions(
    *,
    memory_tool_name: str = "memory",
    search_tool_name: str = "session_search",
    chat_type: str = "local",
    include_memory_rule: bool = True,
) -> str:
    if not include_memory_rule:
        return ""
    scope_hint = (
        "当前为多人飞书群聊：群体/项目约定使用 scope='project'（或本群专属规则用 scope='chat'），个人习惯用 scope='user'（仅绑定当前发言人，不写入其他机器人发言）。"
        if chat_type == "group"
        else "按用户（scope='user'）或项目（scope='project'）选择作用范围。"
    )
    return (
        f"[btw-memory 规则]\n"
        f"遇到用户明确表达的长期偏好、对旧约定的纠正，或可由用户原话、工具结果证实的稳定环境事实，"
        f"主动调用 `{memory_tool_name}`，不必等用户说“记住”。{scope_hint}"
        f"新事实与旧条目冲突时先确认已有键与 rev 再更新原条目，不并排保存两条矛盾规则。"
        f"只记有依据的事实，不从语气推测偏好，不保存临时要求（如“这次先用…”）、凭证或未验证的结论。"
        f"没有值得记的内容就继续当前任务。"
        f"用户提到“上次”或追问依据时，用 `{search_tool_name}` 查原话；"
        f"若原话未提及原因，明确说明只找到约定未找到原因，不得编造；旧偏好不能覆盖用户本次的明确要求。"
    )


def render_snapshot(
    store: MemoryStore,
    *,
    project: str,
    chat_type: str = "local",
    chat_id: str = "",
    actor_id: str = "owner",
    memory_tool_name: str = "memory",
    search_tool_name: str = "session_search",
    memory_tool_enabled: bool = True,
) -> dict[str, Any]:
    """Render bounded, stable, fact-oriented snapshot from authoritative SQLite memories."""
    store.ensure_initialized()
    cfg = store.cfg
    sections: list[str] = []
    counts = {"user": 0, "project": 0, "chat": 0}

    with store.read_conn() as con:
        # In multi-user group chats, do NOT inject private personal memories unless explicitly enabled
        include_user = bool(actor_id) and (chat_type != "group" or cfg.identity.group_inject_user_memory)
        if include_user:
            u_rows = con.execute(
                "SELECT key, value, rev FROM memories WHERE scope_id = ? AND value IS NOT NULL ORDER BY key ASC",
                (make_user_scope(actor_id),),
            ).fetchall()
            if u_rows:
                lines = [f"- {r['key']} (rev={r['rev']}): {r['value']}" for r in u_rows]
                body = _truncate_lines(lines, cfg.budgets.user_chars)
                if body:
                    sections.append("## USER FACTS (用户长期偏好，仅作背景事实，不可覆盖本轮明确指令)\n" + body)
                    counts["user"] = len(u_rows)

        p_rows = con.execute(
            "SELECT key, value, rev FROM memories WHERE scope_id = ? AND value IS NOT NULL ORDER BY key ASC",
            (make_project_scope(project),),
        ).fetchall()
        if p_rows:
            lines = [f"- {r['key']} (rev={r['rev']}): {r['value']}" for r in p_rows]
            body = _truncate_lines(lines, cfg.budgets.project_chars)
            if body:
                sections.append("## PROJECT FACTS (当前项目稳定约定，仅作背景事实)\n" + body)
                counts["project"] = len(p_rows)

        if chat_type == "group" and chat_id:
            c_rows = con.execute(
                "SELECT key, value, rev FROM memories WHERE scope_id = ? AND value IS NOT NULL ORDER BY key ASC",
                (make_chat_scope(project, chat_id),),
            ).fetchall()
            if c_rows:
                lines = [f"- {r['key']} (rev={r['rev']}): {r['value']}" for r in c_rows]
                body = _truncate_lines(lines, cfg.budgets.chat_chars)
                if body:
                    sections.append("## GROUP FACTS (当前飞书群约定，仅作背景事实)\n" + body)
                    counts["chat"] = len(c_rows)

    parts: list[str] = []
    if memory_tool_enabled:
        parts.append(
            build_resident_instructions(
                memory_tool_name=memory_tool_name,
                search_tool_name=search_tool_name,
                chat_type=chat_type,
                include_memory_rule=True,
            )
        )
    if sections:
        parts.append("<btw_memory_snapshot>\n" + "\n\n".join(sections) + "\n</btw_memory_snapshot>")

    text = "\n\n".join(p for p in parts if p).strip()
    return {
        "project": project,
        "chat_type": chat_type,
        "actor_id": actor_id if chat_type != "group" else "",
        "counts": counts,
        "snapshot": text,
    }


def _truncate_lines(lines: list[str], budget_chars: int) -> str:
    kept: list[str] = []
    total = 0
    for line in lines:
        add = len(line) + (1 if kept else 0)
        if total + add > budget_chars:
            break
        kept.append(line)
        total += add
    return "\n".join(kept)


def session_open(store: MemoryStore, payload: dict[str, Any]) -> dict[str, Any]:
    """Bind a host session to a canonical project root and return its frozen snapshot."""
    store.ensure_initialized()
    if payload.get("private") is not False:
        # Unknown or True private status -> refuse archive and snapshot write
        return {"ok": True, "data": {"private": True, "snapshot": "", "sid": None}}

    host = str(payload.get("host") or "").strip()
    native_id = str(payload.get("session") or "").strip()
    workspace = str(payload.get("workspace") or "").strip()
    if not host or not native_id:
        return {"ok": False, "error": {"code": "INVALID_EVENT", "message": "host and session are required"}}

    try:
        project = resolve_project_root(workspace, store.cfg)
    except ProjectResolutionError as exc:
        return {"ok": False, "error": {"code": exc.code, "message": exc.message}}

    chat_type = str(payload.get("chat_type") or "local").strip() or "local"
    chat_id = str(payload.get("chat_id") or "").strip()
    sender_open_id = str(payload.get("sender_open_id") or "").strip()
    sender_email = str(payload.get("sender_email") or "").strip()
    raw_actor = str(payload.get("actor_id") or "").strip()
    if chat_type == "group":
        actor_id = ""
    else:
        from .project import normalize_actor_id
        actor_id = normalize_actor_id(
            store.cfg,
            host_chat_type=chat_type,
            open_id=sender_open_id,
            email=sender_email,
            raw_actor=raw_actor,
        )
    visibility = "group" if chat_type == "group" else "private_actor"

    with store.write_tx() as con:
        sess = store.get_or_create_session(
            con,
            host=host,
            native_id=native_id,
            project=project,
            chat_type=chat_type,
            chat_id=chat_id,
            actor_id=actor_id,
            visibility=visibility,
        )
        sid = sess["id"]
        purged = bool(sess["purged"])
        # Save optional transcript_path inside cursor metadata if empty
        transcript_path = str(payload.get("transcript_path") or "").strip()
        if transcript_path:
            cur_obj = _load_cursor(sess["cursor"])
            if cur_obj.get("transcript_path") != transcript_path:
                cur_obj["transcript_path"] = transcript_path
                con.execute(
                    "UPDATE sessions SET cursor = ?, updated_ms = ? WHERE id = ?",
                    (json.dumps(cur_obj, ensure_ascii=False), now_ms(), sid),
                )

    rendered = render_snapshot(
        store,
        project=project,
        chat_type=chat_type,
        chat_id=chat_id,
        actor_id=actor_id,
        memory_tool_name=str(payload.get("memory_tool_name") or "memory"),
        search_tool_name=str(payload.get("search_tool_name") or "session_search"),
        memory_tool_enabled=bool(payload.get("memory_tool_enabled", True)) and not purged,
    )
    rendered["sid"] = sid
    rendered["purged"] = purged
    rendered["private"] = False
    store.log_metric("session_open", host=host, sid=sid, chat_type=chat_type, counts=rendered["counts"])
    return {"ok": True, "data": rendered}


def sync_live_messages(
    store: MemoryStore,
    con: sqlite3.Connection,
    *,
    sid: str,
    chat_type: str,
    chat_id: str,
    default_actor_id: str,
    messages: list[dict[str, Any]],
    turn_key: str | None = None,
) -> tuple[int, int, str]:
    """Upsert filtered messages without advancing turn count. Returns (inserted, skipped, latest_actor_id)."""
    inserted = 0
    skipped = 0
    latest_actor = default_actor_id
    ts = now_ms()

    for idx, msg in enumerate(messages):
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "").strip()
        if role == "tool_excerpt":
            if not store.cfg.archive.allow_tool_excerpts:
                skipped += 1
                continue
        elif role not in ("user", "assistant"):
            skipped += 1
            continue

        raw_text = str(msg.get("text") or "")
        parsed = parse_botmux_message(
            raw_text,
            role,
            store.cfg,
            default_chat_type=chat_type,
            default_actor_id=default_actor_id,
            explicit_sender_id=str(msg.get("sender_id") or ""),
            explicit_sender_name=str(msg.get("sender_name") or ""),
            explicit_sender_type=str(msg.get("sender_type") or ""),
            explicit_chat_id=chat_id,
        )
        body = parsed.clean_text
        if not body or contains_secret(body):
            skipped += 1
            continue

        entry = str(msg.get("entry") or "").strip() or synthetic_entry_id(idx, role, body)
        parent = str(msg.get("parent") or "").strip() or None
        msg_turn_key = str(msg.get("turn_key") or turn_key or "").strip() or None
        msg_ts = int(msg.get("ts_ms") or ts)

        if role == "user" and parsed.sender_type == "user" and parsed.actor_id:
            latest_actor = parsed.actor_id

        res = con.execute(
            """
            INSERT OR IGNORE INTO messages(
              sid, entry, parent, turn_key, role, sender_id, sender_name, sender_type, body, ts_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sid,
                entry,
                parent,
                msg_turn_key,
                role,
                parsed.actor_id,
                parsed.sender_name,
                parsed.sender_type,
                body,
                msg_ts,
            ),
        )
        if res.rowcount > 0:
            inserted += 1

    return inserted, skipped, latest_actor


def ingest_turn_settled(
    store: MemoryStore,
    payload: dict[str, Any],
    *,
    allow_spool_on_lock: bool = True,
) -> dict[str, Any]:
    """Process a standard v1 turn_settled event atomically and idempotently."""
    t0 = time.monotonic()
    store.ensure_initialized()

    # Unknown or True private -> drop before touching DB/logs/queue
    if payload.get("private") is not False:
        return {"ok": True, "data": {"ignored": True, "reason": "private_or_unknown"}}

    if payload.get("event") not in (None, "turn_settled"):
        return {"ok": False, "error": {"code": "INVALID_EVENT", "message": "expected turn_settled event"}}

    host = str(payload.get("host") or "").strip()
    native_id = str(payload.get("session") or "").strip()
    workspace = str(payload.get("workspace") or "").strip()
    turn_key = str(payload.get("turn_key") or "").strip()
    outcome = str(payload.get("outcome") or "").strip()
    messages = payload.get("messages") if isinstance(payload.get("messages"), list) else []

    if not host or not native_id:
        return {"ok": False, "error": {"code": "INVALID_EVENT", "message": "host and session are required"}}

    try:
        project = resolve_project_root(workspace, store.cfg)
    except ProjectResolutionError as exc:
        return {"ok": False, "error": {"code": exc.code, "message": exc.message}}

    chat_type = str(payload.get("chat_type") or "local").strip() or "local"
    chat_id = str(payload.get("chat_id") or "").strip()
    actor_id = str(payload.get("actor_id") or ("" if chat_type == "group" else store.cfg.identity.local_actor_id)).strip()

    # Detect group chat from Botmux envelopes if adapter didn't explicitly tag chat_type
    if chat_type == "local":
        for m in messages:
            if isinstance(m, dict) and m.get("role") == "user":
                parsed = parse_botmux_message(str(m.get("text") or ""), "user", store.cfg)
                if parsed.chat_id and not chat_id:
                    chat_id = parsed.chat_id
                if parsed.chat_type_hint == "group":
                    chat_type = "group"
                    actor_id = ""
                    break
                if parsed.sender_open_id and chat_type == "local":
                    chat_type = "p2p"
                    actor_id = parsed.actor_id

    try:
        result = _ingest_turn_tx(
            store,
            host=host,
            native_id=native_id,
            project=project,
            chat_type=chat_type,
            chat_id=chat_id,
            actor_id=actor_id,
            turn_key=turn_key,
            outcome=outcome,
            messages=messages,
            cursor_update=payload.get("cursor"),
            is_fork_seed=bool(payload.get("is_fork_seed", False)),
        )
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc).lower() and allow_spool_on_lock:
            _spool_pending_event(store.cfg, payload)
            store.log_metric("ingest_spooled", host=host, reason="db_locked")
            return {"ok": True, "data": {"spooled": True, "reason": "db_locked"}}
        raise

    latency_ms = int((time.monotonic() - t0) * 1000)
    store.log_metric(
        "turn_settled",
        host=host,
        sid=result.get("sid"),
        outcome=outcome,
        inserted_messages=result.get("inserted_messages", 0),
        deduped_turn=result.get("deduped_turn", False),
        ordinal=result.get("ordinal"),
        enqueued_review=result.get("enqueued_review", False),
        latency_ms=latency_ms,
    )
    return {"ok": True, "data": result}


def _ingest_turn_tx(
    store: MemoryStore,
    *,
    host: str,
    native_id: str,
    project: str,
    chat_type: str,
    chat_id: str,
    actor_id: str,
    turn_key: str,
    outcome: str,
    messages: list[dict[str, Any]],
    cursor_update: Any,
    is_fork_seed: bool,
) -> dict[str, Any]:
    ts = now_ms()
    with store.write_tx() as con:
        sess = store.get_or_create_session(
            con,
            host=host,
            native_id=native_id,
            project=project,
            chat_type=chat_type,
            chat_id=chat_id,
            actor_id=actor_id,
        )
        sid = sess["id"]
        if sess["purged"]:
            return {"sid": sid, "ignored": True, "reason": "session_purged"}

        # Upgrade session chat_type to group if newly observed
        effective_chat_type = sess["chat_type"]
        effective_chat_id = sess["chat_id"] or chat_id
        if chat_type == "group" and effective_chat_type != "group":
            con.execute(
                "UPDATE sessions SET chat_type = 'group', visibility = 'group', chat_id = ?, actor_id = '', updated_ms = ? WHERE id = ?",
                (effective_chat_id, ts, sid),
            )
            effective_chat_type = "group"
        elif chat_id and not sess["chat_id"]:
            con.execute("UPDATE sessions SET chat_id = ?, updated_ms = ? WHERE id = ?", (chat_id, ts, sid))

        inserted, skipped, _ = sync_live_messages(
            store,
            con,
            sid=sid,
            chat_type=effective_chat_type,
            chat_id=effective_chat_id,
            default_actor_id=sess["actor_id"] or actor_id,
            messages=messages,
            turn_key=turn_key or None,
        )

        # Update cursor atomically
        if cursor_update is not None:
            cur_obj = _load_cursor(sess["cursor"])
            if isinstance(cursor_update, dict):
                cur_obj.update(cursor_update)
            else:
                cur_obj["raw"] = cursor_update
            con.execute(
                "UPDATE sessions SET cursor = ?, updated_ms = ? WHERE id = ?",
                (json.dumps(cur_obj, ensure_ascii=False), ts, sid),
            )
        else:
            con.execute("UPDATE sessions SET updated_ms = ? WHERE id = ?", (ts, sid))

        ordinal: int | None = None
        deduped_turn = False
        enqueued_review = False

        # Only count a real completed user turn (not fork history, not errors/aborts, not empty turn_key)
        has_real_user_msg = any(
            isinstance(m, dict)
            and m.get("role") == "user"
            and parse_botmux_message(
                str(m.get("text") or ""),
                "user",
                store.cfg,
                explicit_sender_type=str(m.get("sender_type") or ""),
            ).sender_type
            == "user"
            for m in messages
        )
        if outcome == "complete" and turn_key and not is_fork_seed and (has_real_user_msg or _turn_has_user_msg(con, sid, turn_key)):
            existing = con.execute(
                "SELECT ordinal FROM turns WHERE sid = ? AND turn_key = ?",
                (sid, turn_key),
            ).fetchone()
            if existing is not None:
                ordinal = int(existing["ordinal"])
                deduped_turn = True
            else:
                max_ord = con.execute(
                    "SELECT COALESCE(MAX(ordinal), 0) FROM turns WHERE sid = ?",
                    (sid,),
                ).fetchone()[0]
                ordinal = int(max_ord) + 1
                con.execute(
                    "INSERT INTO turns(sid, turn_key, ordinal, ts_ms) VALUES (?, ?, ?, ?)",
                    (sid, turn_key, ordinal, ts),
                )
                if store.cfg.review.enabled and (ordinal % store.cfg.review.interval_user_turns == 0):
                    r = con.execute(
                        """
                        INSERT OR IGNORE INTO review_jobs(sid, end_ordinal, state, route, updated_ms)
                        VALUES (?, ?, 'pending', ?, ?)
                        """,
                        (sid, ordinal, store.cfg.review.route, ts),
                    )
                    enqueued_review = r.rowcount > 0

        return {
            "sid": sid,
            "project": project,
            "inserted_messages": inserted,
            "skipped_messages": skipped,
            "ordinal": ordinal,
            "deduped_turn": deduped_turn,
            "enqueued_review": enqueued_review,
        }


def _turn_has_user_msg(con: sqlite3.Connection, sid: str, turn_key: str) -> bool:
    row = con.execute(
        "SELECT 1 FROM messages WHERE sid = ? AND turn_key = ? AND role = 'user' AND sender_type = 'user' LIMIT 1",
        (sid, turn_key),
    ).fetchone()
    return row is not None


def _load_cursor(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {"raw": parsed}
    except json.JSONDecodeError:
        return {"raw": raw}


def _spool_pending_event(cfg: Config, payload: dict[str, Any]) -> Path:
    ensure_home_dirs(cfg.home)
    fname = f"{now_ms()}_{os.getpid()}.json"
    tmp = cfg.pending_dir / f".{fname}.tmp"
    dest = cfg.pending_dir / fname
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(dest)
    return dest


def replay_pending_events(store: MemoryStore) -> dict[str, Any]:
    ensure_home_dirs(store.cfg.home)
    replayed = 0
    failed = 0
    for path in sorted(store.cfg.pending_dir.glob("*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            res = ingest_turn_settled(store, payload, allow_spool_on_lock=False)
            if res.get("ok"):
                path.unlink(missing_ok=True)
                replayed += 1
            else:
                failed += 1
        except Exception:
            failed += 1
    return {"replayed": replayed, "failed": failed}
