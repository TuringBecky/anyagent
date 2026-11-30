"""TRAE CLI (`traecli`) lifecycle hook handler (SessionStart / PreToolUse / Stop) and rollout transcript reader."""

from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import re
from typing import Any

from .agy_hook import issue_binding, spawn_background_consolidate, spawn_background_worker
from .evidence import synthetic_entry_id
from .ingest import _load_cursor, ingest_turn_settled, session_open
from .project import ProjectResolutionError, resolve_unique_project
from .store import MemoryStore, now_ms


TRAE_MCP_TOOL_RE = re.compile(r"^mcp__(?:btw[-_]memory|agent[-_]memory)__(memory|session_search|memory_policy)$")
_INJECTED_USER_PREFIXES = (
    "<system-reminder>",
    "<environment_context>",
    "<btw_memory_snapshot>",
    "[btw-memory ",
    "[agent-memory ",
)


def _iso_to_ms(ts: Any) -> int:
    if isinstance(ts, (int, float)):
        val = int(ts)
        # Convert epoch seconds to milliseconds if needed
        return val * 1000 if 0 < val < 10_000_000_000 else val
    if isinstance(ts, str) and ts.strip():
        try:
            s = ts.strip().replace("Z", "+00:00")
            # Python fromisoformat handles up to 6 fractional digits; trim nanoseconds if present
            s = re.sub(r"(\.\d{6})\d+", r"\1", s)
            return int(datetime.fromisoformat(s).timestamp() * 1000)
        except ValueError:
            pass
    return now_ms()


def _is_traecli_private(payload: dict[str, Any]) -> bool:
    if payload.get("private") is True:
        return True
    for env_key in ("BTW_MEMORY_PRIVATE", "AGENT_MEMORY_PRIVATE"):
        if os.environ.get(env_key, "").strip().lower() in ("1", "true", "yes"):
            return True
    if not str(payload.get("session_id") or "").strip():
        return True
    # `traecli exec --ephemeral` sets transcript_path to null; treat non-persisted sessions as private
    if not str(payload.get("transcript_path") or "").strip():
        return True
    return False


def _resolve_traecli_project(store: MemoryStore, payload: dict[str, Any]) -> str:
    cwd = str(payload.get("cwd") or "").strip()
    if not cwd:
        for sub_key in ("user_prompt_submit", "pre_tool_use", "post_tool_use"):
            sub = payload.get(sub_key)
            if isinstance(sub, dict) and str(sub.get("cwd") or "").strip():
                cwd = str(sub["cwd"]).strip()
                break
    return resolve_unique_project([cwd] if cwd else [], store.cfg)


def _extract_content_text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if isinstance(block, str):
            if block.strip():
                parts.append(block.strip())
        elif isinstance(block, dict):
            btype = str(block.get("type") or "").lower()
            if btype in ("text", "input_text", "output_text", "") and isinstance(block.get("text"), str):
                t = block["text"].strip()
                if t:
                    parts.append(t)
    return "\n".join(parts).strip()


def _is_injected_wrapper(text: str) -> bool:
    s = text.lstrip()
    return any(s.startswith(prefix) for prefix in _INJECTED_USER_PREFIXES)


def read_traecli_transcript_delta(
    transcript_path: str,
    *,
    start_offset: int = 0,
    last_ordinal: int = -1,
    file_inode: int | None = None,
) -> dict[str, Any]:
    """Incrementally parse TRAE CLI rollout JSONL safely.

    Prefers structured `event_msg` `item_completed` (`UserMessage` / `AgentMessage`) records which exclude
    system-reminder / environment_context wrappers and reasoning/tool noise, with clean fallback to
    `response_item` messages when reading minimal/legacy rollout logs.
    """
    p = Path(transcript_path)
    if not p.is_file():
        return {
            "ok": False,
            "reason": "missing_file",
            "messages": [],
            "latest_user_turn_key": "",
            "latest_user_entry": "",
            "cursor": {"offset": start_offset, "last_ordinal": last_ordinal, "transcript_path": transcript_path},
        }

    st = p.stat()
    cur_inode = st.st_ino
    cur_size = st.st_size
    offset = start_offset

    if (file_inode is not None and cur_inode != file_inode) or cur_size < offset:
        offset = 0
        last_ordinal = -1

    with p.open("rb") as f:
        f.seek(offset)
        raw_bytes = f.read()

    if not raw_bytes:
        return {
            "ok": True,
            "messages": [],
            "latest_user_turn_key": "",
            "latest_user_entry": "",
            "cursor": {
                "offset": offset,
                "last_ordinal": last_ordinal,
                "inode": cur_inode,
                "transcript_path": transcript_path,
            },
        }

    last_nl = raw_bytes.rfind(b"\n")
    if last_nl == -1:
        return {
            "ok": True,
            "messages": [],
            "latest_user_turn_key": "",
            "latest_user_entry": "",
            "cursor": {
                "offset": offset,
                "last_ordinal": last_ordinal,
                "inode": cur_inode,
                "transcript_path": transcript_path,
            },
        }

    complete_chunk = raw_bytes[: last_nl + 1]
    next_offset = offset + len(complete_chunk)

    primary_msgs: list[dict[str, Any]] = []
    fallback_msgs: list[dict[str, Any]] = []
    primary_turn_key = ""
    primary_user_entry = ""
    fallback_turn_key = ""
    fallback_user_entry = ""
    max_ord = last_ordinal

    lines = complete_chunk.decode("utf-8", errors="replace").splitlines()
    for line_no, line in enumerate(lines):
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            return {
                "ok": False,
                "reason": "parse_error",
                "messages": [],
                "latest_user_turn_key": "",
                "latest_user_entry": "",
                "cursor": {
                    "offset": offset,
                    "last_ordinal": last_ordinal,
                    "inode": cur_inode,
                    "transcript_path": transcript_path,
                },
            }

        ord_raw = obj.get("ordinal")
        ord_num = int(ord_raw) if isinstance(ord_raw, int) else (max_ord + 1)
        if ord_num <= last_ordinal and offset > 0:
            continue
        if ord_num > max_ord:
            max_ord = ord_num

        ev_type = str(obj.get("type") or "")
        pl = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
        pl_type = str(pl.get("type") or "")

        if ev_type == "event_msg" and pl_type == "item_completed":
            item = pl.get("item") if isinstance(pl.get("item"), dict) else {}
            itype = str(item.get("type") or "")
            if itype == "UserMessage":
                text = _extract_content_text(item.get("content"))
                if not text or _is_injected_wrapper(text):
                    continue
                entry = str(item.get("id") or "").strip() or (
                    f"ord:{ord_num}" if isinstance(ord_raw, int) else synthetic_entry_id(line_no, "user", text)
                )
                turn_id = str(pl.get("turn_id") or "").strip()
                tkey = turn_id or entry
                primary_turn_key = tkey
                primary_user_entry = entry
                ts_ms = _iso_to_ms(pl.get("completed_at_ms") or obj.get("timestamp"))
                primary_msgs.append(
                    {
                        "entry": entry,
                        "parent": None,
                        "turn_key": tkey,
                        "role": "user",
                        "text": text,
                        "ts_ms": ts_ms,
                    }
                )
            elif itype == "AgentMessage":
                text = _extract_content_text(item.get("content"))
                if not text:
                    continue
                entry = str(item.get("id") or "").strip() or (
                    f"ord:{ord_num}" if isinstance(ord_raw, int) else synthetic_entry_id(line_no, "assistant", text)
                )
                turn_id = str(pl.get("turn_id") or "").strip()
                tkey = turn_id or primary_turn_key or None
                ts_ms = _iso_to_ms(pl.get("completed_at_ms") or obj.get("timestamp"))
                primary_msgs.append(
                    {
                        "entry": entry,
                        "parent": primary_user_entry or None,
                        "turn_key": tkey,
                        "role": "assistant",
                        "text": text,
                        "ts_ms": ts_ms,
                    }
                )
        elif ev_type == "response_item" and pl_type == "message":
            role = str(pl.get("role") or "")
            if role not in ("user", "assistant"):
                continue
            text = _extract_content_text(pl.get("content"))
            if not text or (role == "user" and _is_injected_wrapper(text)):
                continue
            meta_pt = pl.get("internal_chat_message_metadata_passthrough")
            turn_id = str(meta_pt.get("turn_id") or "").strip() if isinstance(meta_pt, dict) else ""
            entry = str(pl.get("id") or "").strip() or (
                f"ord:{ord_num}" if isinstance(ord_raw, int) else synthetic_entry_id(line_no, role, text)
            )
            if role == "user":
                fallback_turn_key = turn_id or entry
                fallback_user_entry = entry
            tkey = turn_id or fallback_turn_key or None
            fallback_msgs.append(
                {
                    "entry": entry,
                    "parent": None if role == "user" else (fallback_user_entry or None),
                    "turn_key": tkey,
                    "role": role,
                    "text": text,
                    "ts_ms": _iso_to_ms(obj.get("timestamp")),
                }
            )

    if primary_msgs:
        msgs = primary_msgs
        latest_tkey = primary_turn_key
        latest_uentry = primary_user_entry
    else:
        msgs = fallback_msgs
        latest_tkey = fallback_turn_key
        latest_uentry = fallback_user_entry

    return {
        "ok": True,
        "messages": msgs,
        "latest_user_turn_key": latest_tkey,
        "latest_user_entry": latest_uentry,
        "cursor": {
            "offset": next_offset,
            "last_ordinal": max_ord,
            "inode": cur_inode,
            "transcript_path": transcript_path,
        },
    }


def read_traecli_live_tail(transcript_path: str, *, max_messages: int = 20) -> list[dict[str, Any]]:
    """Read recent visible user/assistant messages from TRAE CLI rollout without modifying stored cursor."""
    if not transcript_path:
        return []
    res = read_traecli_transcript_delta(transcript_path, start_offset=0, last_ordinal=-1)
    msgs = res.get("messages") if isinstance(res.get("messages"), list) else []
    return msgs[-max_messages:]


def _match_traecli_logical_tool(tool_name: str) -> str:
    m = TRAE_MCP_TOOL_RE.match(tool_name)
    if m:
        return m.group(1)
    if any(tag in tool_name for tag in ("btw-memory", "btw_memory", "agent-memory", "agent_memory")):
        if tool_name.endswith("__memory_policy") or tool_name == "memory_policy":
            return "memory_policy"
        if tool_name.endswith("__memory") or tool_name == "memory":
            return "memory"
        if tool_name.endswith("__session_search") or tool_name == "session_search":
            return "session_search"
    return ""


def handle_traecli_open(store: MemoryStore, payload: dict[str, Any]) -> dict[str, Any]:
    """Handle TRAE CLI SessionStart hook: bind session and inject frozen memory snapshot via additionalContext."""
    if _is_traecli_private(payload):
        return {}
    try:
        project = _resolve_traecli_project(store, payload)
    except ProjectResolutionError as exc:
        store.log_metric("traecli_open_skipped", reason=exc.code)
        return {}

    session_id = str(payload.get("session_id") or "").strip()
    transcript_path = str(payload.get("transcript_path") or "").strip()

    res = session_open(
        store,
        {
            "host": "traecli",
            "session": session_id,
            "workspace": project,
            "transcript_path": transcript_path,
            "chat_type": "local",
            "actor_id": store.cfg.identity.local_actor_id,
            "private": False,
            "memory_tool_name": "memory (MCP server: btw-memory)",
            "search_tool_name": "session_search (MCP server: btw-memory)",
            "policy_tool_name": "memory_policy (MCP server: btw-memory)",
            "memory_tool_enabled": True,
        },
    )
    if not res.get("ok"):
        return {}
    snapshot = str(res["data"].get("snapshot") or "").strip()
    if not snapshot:
        return {}
    return {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": snapshot,
        }
    }


def handle_traecli_bind(store: MemoryStore, payload: dict[str, Any]) -> dict[str, Any]:
    """Handle TRAE CLI PreToolUse hook: inject one-time _binding into btw-memory MCP tool_input."""
    pre = payload.get("pre_tool_use") if isinstance(payload.get("pre_tool_use"), dict) else {}
    tool_name = str(payload.get("tool_name") or pre.get("tool_name") or "").strip()
    logical_tool = _match_traecli_logical_tool(tool_name)
    if not logical_tool:
        return {}

    if _is_traecli_private(payload):
        return {}

    try:
        project = _resolve_traecli_project(store, payload)
    except ProjectResolutionError:
        return {}

    session_id = str(payload.get("session_id") or "").strip()
    transcript_path = str(payload.get("transcript_path") or "").strip()
    raw_input = payload.get("tool_input")
    if not isinstance(raw_input, dict):
        raw_input = pre.get("tool_input") if isinstance(pre.get("tool_input"), dict) else {}

    token = issue_binding(
        store,
        host="traecli",
        native_id=session_id,
        project=project,
        tool_name=logical_tool,
        transcript_path=transcript_path,
        chat_type="local",
        actor_id=store.cfg.identity.local_actor_id,
    )
    updated_input = dict(raw_input)
    updated_input["_binding"] = token
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow",
            "updatedInput": updated_input,
        }
    }


def handle_traecli_stop(store: MemoryStore, payload: dict[str, Any], *, spawn_worker: bool = True) -> dict[str, Any]:
    """Handle TRAE CLI Stop hook: incrementally archive rollout delta and spawn detached review worker if due."""
    if _is_traecli_private(payload):
        return {}
    if payload.get("stop_hook_active") is True:
        return {}

    try:
        project = _resolve_traecli_project(store, payload)
    except ProjectResolutionError as exc:
        store.log_metric("traecli_stop_skipped", reason=exc.code)
        return {}

    session_id = str(payload.get("session_id") or "").strip()
    transcript_path = str(payload.get("transcript_path") or "").strip()
    if not transcript_path:
        return {}

    store.ensure_initialized()
    sid = store.make_sid("traecli", session_id, project)
    prev_cursor: dict[str, Any] = {}
    with store.read_conn() as con:
        row = con.execute("SELECT cursor, purged FROM sessions WHERE id = ?", (sid,)).fetchone()
        if row is not None:
            if row["purged"]:
                return {}
            prev_cursor = _load_cursor(row["cursor"])

    delta = read_traecli_transcript_delta(
        transcript_path,
        start_offset=int(prev_cursor.get("offset", 0)),
        last_ordinal=int(prev_cursor.get("last_ordinal", -1)),
        file_inode=prev_cursor.get("inode"),
    )
    if not delta.get("ok"):
        store.log_metric("traecli_transcript_warn", sid=sid, reason=delta.get("reason"))
        return {}

    msgs = list(delta.get("messages") or [])
    turn_id = str(payload.get("turn_id") or "").strip()
    turn_key = turn_id or str(delta.get("latest_user_turn_key") or "")

    # If the rollout writer has not flushed the final AgentMessage yet when Stop fires, capture last_assistant_message
    last_asst = str(payload.get("last_assistant_message") or "").strip()
    if last_asst:
        has_asst = any(m.get("role") == "assistant" and str(m.get("text") or "").strip() == last_asst for m in msgs)
        if not has_asst:
            asst_entry = f"turn:{turn_id}:assistant" if turn_id else synthetic_entry_id(len(msgs), "assistant", last_asst)
            msgs.append(
                {
                    "entry": asst_entry,
                    "parent": str(delta.get("latest_user_entry") or "") or None,
                    "turn_key": turn_key or None,
                    "role": "assistant",
                    "text": last_asst,
                    "ts_ms": now_ms(),
                }
            )

    if not turn_key and msgs:
        for m in reversed(msgs):
            if m.get("turn_key"):
                turn_key = str(m["turn_key"])
                break
    if not turn_key and not msgs:
        return {}

    res = ingest_turn_settled(
        store,
        {
            "v": 1,
            "event": "turn_settled",
            "host": "traecli",
            "session": session_id,
            "workspace": project,
            "turn_key": turn_key,
            "outcome": "complete",
            "private": False,
            "chat_type": "local",
            "actor_id": store.cfg.identity.local_actor_id,
            "messages": msgs,
            "cursor": delta["cursor"],
        },
    )

    if spawn_worker and res.get("ok"):
        rdata = res.get("data") or {}
        if rdata.get("enqueued_review"):
            spawn_background_worker(store)
        if rdata.get("trigger_consolidate") and rdata.get("project"):
            spawn_background_consolidate(store, str(rdata["project"]))

    return {}
