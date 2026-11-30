"""Dynamic runtime policy engine: channel->context bindings, channel muting, privacy rules, admin auth, and auto-guard."""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

from .config import Config
from .evidence import check_content_policy, normalize_ws, parse_botmux_message, verify_evidence_in_session
from .project import make_context_scope, resolve_context_id
from .store import MemoryStore, now_ms


CONTEXT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def normalize_context_id(raw: str) -> str:
    s = (raw or "").strip().lower()
    s = re.sub(r"[\s/]+", "_", s)
    s = re.sub(r"[^a-z0-9._-]", "", s)
    return s.strip("._-")[:64]


def get_dynamic_privacy_rules(con: sqlite3.Connection, project: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return (extra_keywords, extra_patterns) from dynamic policy_rules table."""
    rows = con.execute(
        "SELECT kind, value FROM policy_rules WHERE project = ? AND kind IN ('deny_keyword', 'deny_pattern')",
        (project,),
    ).fetchall()
    kws = tuple(r["value"] for r in rows if r["kind"] == "deny_keyword" and r["value"])
    pats = tuple(r["value"] for r in rows if r["kind"] == "deny_pattern" and r["value"])
    return kws, pats


def check_effective_content_policy(
    text: str,
    cfg: Config,
    con: sqlite3.Connection | None,
    project: str,
) -> tuple[bool, str]:
    kws: tuple[str, ...] = ()
    pats: tuple[str, ...] = ()
    if con is not None and project:
        try:
            kws, pats = get_dynamic_privacy_rules(con, project)
        except sqlite3.Error:
            pass
    return check_content_policy(text, cfg, extra_keywords=kws, extra_patterns=pats)


def resolve_effective_channel_state(
    con: sqlite3.Connection | None,
    cfg: Config,
    *,
    project: str,
    chat_id: str = "",
    explicit_context_id: str = "",
) -> tuple[str, bool]:
    """Resolve (effective_context_id, is_muted) merging DB channel_bindings (precedence) + static config."""
    muted = False
    db_ctx = ""
    has_db_row = False
    if con is not None and project and chat_id:
        try:
            row = con.execute(
                "SELECT context_id, muted FROM channel_bindings WHERE project = ? AND chat_id = ?",
                (project, chat_id),
            ).fetchone()
            if row is not None:
                has_db_row = True
                db_ctx = str(row["context_id"] or "").strip()
                muted = bool(row["muted"])
        except sqlite3.Error:
            pass

    if explicit_context_id and explicit_context_id.strip():
        return explicit_context_id.strip(), muted
    if has_db_row:
        return db_ctx, muted
    return resolve_context_id(cfg, chat_id=chat_id, explicit_context_id=""), muted


def is_group_project_write_isolated(con: sqlite3.Connection | None, cfg: Config, project: str) -> bool:
    """Determine if group sessions should be prevented from writing workspace-wide `project` memories.

    In default `auto` mode: enabled automatically once >=2 distinct group chat_ids or >=1 context binding exists.
    """
    mode = cfg.contexts.isolate_group_project_writes
    if mode == "true":
        return True
    if mode == "false":
        return False
    # mode == "auto"
    if cfg.contexts.channels:
        return True
    if con is None or not project:
        return False
    try:
        has_binding = con.execute(
            "SELECT 1 FROM channel_bindings WHERE project = ? AND context_id != '' LIMIT 1",
            (project,),
        ).fetchone()
        if has_binding is not None:
            return True
        distinct_groups = con.execute(
            "SELECT COUNT(DISTINCT chat_id) FROM sessions WHERE project = ? AND chat_type = 'group' AND chat_id != ''",
            (project,),
        ).fetchone()[0]
        return int(distinct_groups) >= 2
    except sqlite3.Error:
        return False


def get_admin_actors(con: sqlite3.Connection | None, cfg: Config, project: str) -> set[str]:
    admins: set[str] = set()
    if cfg.identity.owner_open_ids or cfg.identity.owner_emails:
        admins.add(cfg.identity.local_actor_id)
    if con is not None and project:
        try:
            rows = con.execute(
                "SELECT value FROM policy_rules WHERE project = ? AND kind = 'admin_actor'",
                (project,),
            ).fetchall()
            for r in rows:
                if r["value"]:
                    admins.add(str(r["value"]).strip())
        except sqlite3.Error:
            pass
    return admins


def authorize_admin_actor(
    con: sqlite3.Connection,
    cfg: Config,
    *,
    project: str,
    chat_type: str,
    actor_id: str,
    sender_type: str = "user",
) -> tuple[bool, str, str]:
    """Verify whether the caller is authorized to mutate workspace/channel policies.

    Returns (allowed, error_code, error_message).
    """
    if chat_type == "local":
        return True, "", ""
    if sender_type != "user" or not actor_id or actor_id.startswith("app:"):
        return False, "PERMISSION_DENIED", "only verified human owners/admins may change memory policies"
    admins = get_admin_actors(con, cfg, project)
    if not admins:
        return (
            False,
            "ADMIN_NOT_CONFIGURED",
            "no owner/admin configured for remote chat policy changes; configure [identity] owner_emails/owner_open_ids or run `btw-memory policy add-admin`",
        )
    if actor_id not in admins:
        return False, "PERMISSION_DENIED", "only configured owners/admins may change channel bindings or privacy rules"
    return True, "", ""


def list_registered_contexts(
    con: sqlite3.Connection,
    cfg: Config,
    *,
    project: str,
    query: str = "",
) -> list[dict[str, Any]]:
    """List known logical contexts (IDs, display names, aliases, channel counts — never memory values)."""
    by_id: dict[str, dict[str, Any]] = {}
    db_overrides: dict[str, str] = {}
    for r in con.execute(
        "SELECT chat_id, context_id FROM channel_bindings WHERE project = ?",
        (project,),
    ).fetchall():
        db_overrides[str(r["chat_id"])] = str(r["context_id"] or "").strip()

    for ch, cid in cfg.contexts.channels.items():
        if ch in db_overrides:
            continue
        entry = by_id.setdefault(cid, {"context_id": cid, "display_name": cid, "aliases": [], "channels": set()})
        entry["channels"].add(ch)

    for r in con.execute(
        "SELECT context_id, display_name, aliases_json, updated_ms FROM contexts WHERE project = ? ORDER BY context_id",
        (project,),
    ).fetchall():
        cid = r["context_id"]
        try:
            aliases = json.loads(r["aliases_json"])
            if not isinstance(aliases, list):
                aliases = []
        except json.JSONDecodeError:
            aliases = []
        entry = by_id.setdefault(cid, {"context_id": cid, "display_name": cid, "aliases": [], "channels": set()})
        if r["display_name"]:
            entry["display_name"] = r["display_name"]
        entry["aliases"] = sorted(set(entry["aliases"]) | {str(a).strip() for a in aliases if str(a).strip()})

    for ch, cid in db_overrides.items():
        if not cid:
            continue
        entry = by_id.setdefault(cid, {"context_id": cid, "display_name": cid, "aliases": [], "channels": set()})
        entry["channels"].add(ch)

    q = normalize_ws(query).lower()
    out: list[dict[str, Any]] = []
    for cid in sorted(by_id):
        it = by_id[cid]
        if q:
            hay = " ".join([cid, it["display_name"], *it["aliases"]]).lower()
            if q not in hay:
                continue
        out.append(
            {
                "context_id": cid,
                "display_name": it["display_name"],
                "aliases": it["aliases"],
                "channel_count": len(it["channels"]),
            }
        )
    return out


def bind_channel_context(
    store: MemoryStore,
    con: sqlite3.Connection,
    *,
    project: str,
    chat_id: str,
    context_id: str,
    display_name: str = "",
    aliases: list[str] | None = None,
    updated_by: str = "owner",
    source_entry: str = "",
    session_sid: str = "",
) -> dict[str, Any]:
    """Bind a chat_id to a logical context_id, register aliases, and immediately upgrade active session."""
    norm_cid = normalize_context_id(context_id)
    if not norm_cid or not CONTEXT_ID_RE.match(norm_cid):
        raise ValueError("context_id must normalize to lowercase letters/digits/._- (1..64 chars)")
    ts = now_ms()

    # Upsert context metadata (preserving existing aliases)
    existing = con.execute(
        "SELECT display_name, aliases_json FROM contexts WHERE project = ? AND context_id = ?",
        (project, norm_cid),
    ).fetchone()
    merged_aliases: set[str] = set()
    eff_display = display_name.strip()
    if existing is not None:
        if not eff_display:
            eff_display = existing["display_name"]
        try:
            old_a = json.loads(existing["aliases_json"])
            if isinstance(old_a, list):
                merged_aliases.update(str(x).strip() for x in old_a if str(x).strip())
        except json.JSONDecodeError:
            pass
    if aliases:
        merged_aliases.update(str(x).strip() for x in aliases if str(x).strip())
    if display_name.strip() and display_name.strip().lower() != norm_cid:
        merged_aliases.add(display_name.strip())
    if not eff_display:
        eff_display = norm_cid

    con.execute(
        """
        INSERT INTO contexts(project, context_id, display_name, aliases_json, updated_by, updated_ms)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(project, context_id) DO UPDATE SET
          display_name = excluded.display_name,
          aliases_json = excluded.aliases_json,
          updated_by = excluded.updated_by,
          updated_ms = excluded.updated_ms
        """,
        (project, norm_cid, eff_display, json.dumps(sorted(merged_aliases), ensure_ascii=False), updated_by, ts),
    )

    if chat_id:
        con.execute(
            """
            INSERT INTO channel_bindings(project, chat_id, context_id, muted, updated_by, source_entry, updated_ms)
            VALUES (?, ?, ?, 0, ?, ?, ?)
            ON CONFLICT(project, chat_id) DO UPDATE SET
              context_id = excluded.context_id,
              updated_by = excluded.updated_by,
              source_entry = excluded.source_entry,
              updated_ms = excluded.updated_ms
            """,
            (project, chat_id, norm_cid, updated_by, source_entry, ts),
        )
        # Upgrade active group sessions for this chat_id immediately
        con.execute(
            "UPDATE sessions SET context_id = ?, visibility = CASE WHEN chat_type = 'group' THEN 'context' ELSE visibility END, updated_ms = ? WHERE project = ? AND chat_id = ?",
            (norm_cid, ts, project, chat_id),
        )
    elif session_sid:
        con.execute(
            "UPDATE sessions SET context_id = ?, updated_ms = ? WHERE id = ?",
            (norm_cid, ts, session_sid),
        )

    # Fetch active CONTEXT FACTS so the agent gets immediate context on the same turn
    ctx_rows = con.execute(
        "SELECT key, value, rev FROM memories WHERE scope_id = ? AND value IS NOT NULL ORDER BY key ASC",
        (make_context_scope(project, norm_cid),),
    ).fetchall()
    ctx_facts = [{"key": r["key"], "value": r["value"], "rev": int(r["rev"])} for r in ctx_rows]

    return {
        "chat_id": chat_id,
        "context_id": norm_cid,
        "display_name": eff_display,
        "aliases": sorted(merged_aliases),
        "context_facts": ctx_facts,
    }


def unbind_channel_context(
    con: sqlite3.Connection,
    *,
    project: str,
    chat_id: str,
    updated_by: str = "owner",
    source_entry: str = "",
) -> dict[str, Any]:
    ts = now_ms()
    con.execute(
        """
        INSERT INTO channel_bindings(project, chat_id, context_id, muted, updated_by, source_entry, updated_ms)
        VALUES (?, ?, '', 0, ?, ?, ?)
        ON CONFLICT(project, chat_id) DO UPDATE SET
          context_id = '',
          updated_by = excluded.updated_by,
          source_entry = excluded.source_entry,
          updated_ms = excluded.updated_ms
        """,
        (project, chat_id, updated_by, source_entry, ts),
    )
    con.execute(
        "UPDATE sessions SET context_id = '', visibility = CASE WHEN chat_type = 'group' THEN 'group' ELSE visibility END, updated_ms = ? WHERE project = ? AND chat_id = ?",
        (ts, project, chat_id),
    )
    return {"chat_id": chat_id, "context_id": "", "unbound": True}


def set_channel_mute(
    con: sqlite3.Connection,
    *,
    project: str,
    chat_id: str,
    muted: bool,
    updated_by: str = "owner",
    source_entry: str = "",
    cfg: Config | None = None,
) -> dict[str, Any]:
    ts = now_ms()
    mval = 1 if muted else 0
    init_ctx = resolve_context_id(cfg, chat_id=chat_id, explicit_context_id="") if cfg is not None else ""
    con.execute(
        """
        INSERT INTO channel_bindings(project, chat_id, context_id, muted, updated_by, source_entry, updated_ms)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(project, chat_id) DO UPDATE SET
          muted = excluded.muted,
          updated_by = excluded.updated_by,
          source_entry = excluded.source_entry,
          updated_ms = excluded.updated_ms
        """,
        (project, chat_id, init_ctx, mval, updated_by, source_entry, ts),
    )
    return {"chat_id": chat_id, "muted": muted}


def add_policy_rule(
    con: sqlite3.Connection,
    *,
    project: str,
    kind: str,
    value: str,
    updated_by: str = "owner",
    source_entry: str = "",
) -> dict[str, Any]:
    if kind not in ("deny_keyword", "deny_pattern", "admin_actor"):
        raise ValueError(f"unsupported policy rule kind: {kind}")
    clean = value.strip()
    if not clean or len(clean) > 200:
        raise ValueError("policy rule value must be 1..200 chars")
    if kind == "deny_pattern":
        re.compile(clean)  # validate regex syntax
    ts = now_ms()
    con.execute(
        """
        INSERT INTO policy_rules(project, kind, value, updated_by, source_entry, updated_ms)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(project, kind, value) DO UPDATE SET
          updated_by = excluded.updated_by,
          source_entry = excluded.source_entry,
          updated_ms = excluded.updated_ms
        """,
        (project, kind, clean, updated_by, source_entry, ts),
    )
    return {"kind": kind, "value": clean, "status": "added"}


def remove_policy_rule(con: sqlite3.Connection, *, project: str, kind: str, value: str) -> dict[str, Any]:
    res = con.execute(
        "DELETE FROM policy_rules WHERE project = ? AND kind = ? AND value = ?",
        (project, kind, value.strip()),
    )
    return {"kind": kind, "value": value.strip(), "removed": res.rowcount > 0}


def verify_live_human_evidence(
    cfg: Config,
    live_messages: tuple[dict[str, Any], ...],
    *,
    chat_type: str,
    chat_id: str,
    default_actor_id: str,
    evidence: dict[str, Any] | None,
) -> tuple[str, str, str] | None:
    """In-memory evidence verification used for unmute_channel (when channel is muted so messages aren't persisted).

    Returns (entry_id, actor_id, sender_type) or None.
    """
    if not isinstance(evidence, dict):
        return None
    quote = str(evidence.get("quote") or "").strip()
    target_entry = str(evidence.get("entry") or "").strip()
    if not quote and not target_entry:
        return None

    for msg in reversed(live_messages):
        if not isinstance(msg, dict) or msg.get("role") != "user":
            continue
        entry = str(msg.get("entry") or "")
        if target_entry and entry != target_entry:
            continue
        parsed = parse_botmux_message(
            str(msg.get("text") or ""),
            "user",
            cfg,
            default_chat_type=chat_type,
            default_actor_id=default_actor_id,
            explicit_sender_id=str(msg.get("sender_id") or ""),
            explicit_sender_name=str(msg.get("sender_name") or ""),
            explicit_sender_type=str(msg.get("sender_type") or ""),
            explicit_chat_id=chat_id,
        )
        if parsed.sender_type != "user":
            continue
        body = parsed.clean_text
        if not quote or quote in body or normalize_ws(quote).lower() in normalize_ws(body).lower():
            return entry, parsed.actor_id, parsed.sender_type
    return None
