"""Agy 1.5.20 hook handler (SessionStart / PreToolUse / Stop) and transcript reader."""

from __future__ import annotations

from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
from typing import Any

from .evidence import synthetic_entry_id
from .ingest import _load_cursor, ingest_turn_settled, session_open
from .project import ProjectResolutionError, resolve_unique_project
from .store import MemoryStore, now_ms


BINDING_TTL_MS = 120_000


def _iso_to_ms(ts: Any) -> int:
    if isinstance(ts, (int, float)):
        return int(ts)
    if isinstance(ts, str) and ts.strip():
        try:
            s = ts.strip().replace("Z", "+00:00")
            return int(datetime.fromisoformat(s).timestamp() * 1000)
        except ValueError:
            pass
    return now_ms()


def _resolve_agy_project(store: MemoryStore, payload: dict[str, Any]) -> str:
    ws_paths = payload.get("workspacePaths")
    candidates: list[str] = []
    if isinstance(ws_paths, list) and ws_paths:
        candidates = [str(p) for p in ws_paths if str(p).strip()]
    elif payload.get("cwd"):
        candidates = [str(payload["cwd"])]
    return resolve_unique_project(candidates, store.cfg)


def _is_agy_private(payload: dict[str, Any]) -> bool:
    if payload.get("private") is True:
        return True
    for env_key in ("BTW_MEMORY_PRIVATE", "AGENT_MEMORY_PRIVATE"):
        if os.environ.get(env_key, "").strip().lower() in ("1", "true", "yes"):
            return True
    # Missing conversationId or transcriptPath cannot be reliably persisted
    if not str(payload.get("conversationId") or "").strip():
        return True
    return False


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def issue_binding(
    store: MemoryStore,
    *,
    host: str,
    native_id: str,
    project: str,
    tool_name: str,
    transcript_path: str,
    chat_type: str = "local",
    chat_id: str = "",
    actor_id: str = "owner",
) -> str:
    """Create a short-lived one-time binding token; only its SHA-256 hash is stored."""
    store.ensure_initialized()
    token = secrets.token_urlsafe(24)
    ts = now_ms()
    with store.write_tx() as con:
        con.execute("DELETE FROM bindings WHERE expires_ms < ?", (ts,))
        con.execute(
            """
            INSERT INTO bindings(
              token_hash, host, native_id, project, tool_name, transcript_path,
              chat_type, chat_id, actor_id, expires_ms, used
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
            """,
            (
                _hash_token(token),
                host,
                native_id,
                project,
                tool_name,
                transcript_path,
                chat_type,
                chat_id,
                actor_id,
                ts + BINDING_TTL_MS,
            ),
        )
    return token


def consume_binding(
    store: MemoryStore,
    *,
    token: str,
    expected_tool_name: str,
    meta_conversation_id: str = "",
    pinned_project: str = "",
) -> dict[str, Any] | None:
    """Atomically verify and consume a binding token."""
    if not token or not isinstance(token, str):
        return None
    store.ensure_initialized()
    th = _hash_token(token)
    ts = now_ms()
    with store.write_tx() as con:
        row = con.execute("SELECT * FROM bindings WHERE token_hash = ?", (th,)).fetchone()
        if row is None:
            return None
        if int(row["used"]) != 0 or int(row["expires_ms"]) < ts:
            return None
        if row["tool_name"] != expected_tool_name:
            return None
        if meta_conversation_id and row["native_id"] != meta_conversation_id:
            return None
        if pinned_project and row["project"] != pinned_project:
            return None
        con.execute("UPDATE bindings SET used = 1 WHERE token_hash = ?", (th,))
        return dict(row)


def read_agy_transcript_delta(
    transcript_path: str,
    *,
    start_offset: int = 0,
    last_step_index: int = -1,
    file_inode: int | None = None,
) -> dict[str, Any]:
    """Incrementally parse Agy transcript_full.jsonl / transcript.jsonl safely.

    Handles half-written trailing lines, truncation/rotation, and truncated_fields fallback.
    """
    p = Path(transcript_path)
    if not p.is_file():
        return {"ok": False, "reason": "missing_file", "messages": [], "cursor": {"offset": start_offset, "last_step_index": last_step_index}}

    st = p.stat()
    cur_inode = st.st_ino
    cur_size = st.st_size
    offset = start_offset

    # Detect rotation or truncation
    if (file_inode is not None and cur_inode != file_inode) or cur_size < offset:
        offset = 0

    raw_bytes = b""
    with p.open("rb") as f:
        f.seek(offset)
        raw_bytes = f.read()

    if not raw_bytes:
        return {
            "ok": True,
            "messages": [],
            "latest_user_turn_key": "",
            "cursor": {"offset": offset, "last_step_index": last_step_index, "inode": cur_inode, "transcript_path": transcript_path},
        }

    # Preserve incomplete trailing line without advancing past it
    last_nl = raw_bytes.rfind(b"\n")
    if last_nl == -1:
        return {
            "ok": True,
            "messages": [],
            "latest_user_turn_key": "",
            "cursor": {"offset": offset, "last_step_index": last_step_index, "inode": cur_inode, "transcript_path": transcript_path},
        }

    complete_chunk = raw_bytes[: last_nl + 1]
    next_offset = offset + len(complete_chunk)
    full_fallback_cache: dict[int, dict[str, Any]] | None = None

    messages: list[dict[str, Any]] = []
    cur_turn_key = ""
    max_step = last_step_index
    parse_warnings = 0

    lines = complete_chunk.decode("utf-8", errors="replace").splitlines()
    for line_no, line in enumerate(lines):
        s = line.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            parse_warnings += 1
            return {
                "ok": False,
                "reason": "parse_error",
                "messages": [],
                "cursor": {"offset": offset, "last_step_index": last_step_index, "inode": cur_inode, "transcript_path": transcript_path},
            }

        step_idx = obj.get("step_index")
        step_num = int(step_idx) if isinstance(step_idx, int) else (max_step + 1)
        if step_num <= last_step_index and offset > 0:
            continue
        if step_num > max_step:
            max_step = step_num

        ev_type = str(obj.get("type") or "")
        # Fallback to sibling transcript_full.jsonl if compact transcript truncated content
        trunc = obj.get("truncated_fields")
        if isinstance(trunc, list) and "content" in trunc and p.name == "transcript.jsonl":
            if full_fallback_cache is None:
                full_fallback_cache = _load_full_fallback(p.with_name("transcript_full.jsonl"))
            if step_num in full_fallback_cache:
                obj = full_fallback_cache[step_num]

        if ev_type == "USER_INPUT":
            content = str(obj.get("content") or "").strip()
            if not content:
                continue
            entry = f"step:{step_num}" if isinstance(step_idx, int) else synthetic_entry_id(line_no, "user", content)
            cur_turn_key = entry
            messages.append(
                {
                    "entry": entry,
                    "parent": None,
                    "turn_key": cur_turn_key,
                    "role": "user",
                    "text": content,
                    "ts_ms": _iso_to_ms(obj.get("created_at")),
                }
            )
        elif ev_type == "PLANNER_RESPONSE":
            # Only index visible assistant text; skip thinking and tool_calls-only planner steps
            content = str(obj.get("content") or "").strip()
            if not content:
                continue
            entry = f"step:{step_num}" if isinstance(step_idx, int) else synthetic_entry_id(line_no, "assistant", content)
            messages.append(
                {
                    "entry": entry,
                    "parent": cur_turn_key or None,
                    "turn_key": cur_turn_key or None,
                    "role": "assistant",
                    "text": content,
                    "ts_ms": _iso_to_ms(obj.get("created_at")),
                }
            )
        # Explicitly ignore GENERIC tool outputs, thinking-only steps, system steps

    return {
        "ok": True,
        "messages": messages,
        "latest_user_turn_key": cur_turn_key,
        "parse_warnings": parse_warnings,
        "cursor": {
            "offset": next_offset,
            "last_step_index": max_step,
            "inode": cur_inode,
            "transcript_path": transcript_path,
        },
    }


def _load_full_fallback(full_path: Path) -> dict[int, dict[str, Any]]:
    mapping: dict[int, dict[str, Any]] = {}
    if not full_path.is_file():
        return mapping
    try:
        with full_path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                s = line.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                except json.JSONDecodeError:
                    continue
                idx = obj.get("step_index")
                if isinstance(idx, int):
                    mapping[idx] = obj
    except OSError:
        pass
    return mapping


def read_agy_live_tail(transcript_path: str, *, max_messages: int = 20) -> list[dict[str, Any]]:
    """Read recent user/assistant messages from Agy transcript without modifying stored cursor."""
    if not transcript_path:
        return []
    res = read_agy_transcript_delta(transcript_path, start_offset=0, last_step_index=-1)
    msgs = res.get("messages") if isinstance(res.get("messages"), list) else []
    return msgs[-max_messages:]


def handle_agy_open(store: MemoryStore, payload: dict[str, Any]) -> dict[str, Any]:
    """Handle Agy SessionStart hook."""
    if _is_agy_private(payload):
        return {}
    try:
        project = _resolve_agy_project(store, payload)
    except ProjectResolutionError as exc:
        store.log_metric("agy_open_skipped", reason=exc.code)
        return {}

    conv_id = str(payload.get("conversationId") or "").strip()
    transcript_path = str(payload.get("transcriptPath") or "").strip()

    res = session_open(
        store,
        {
            "host": "agy",
            "session": conv_id,
            "workspace": project,
            "transcript_path": transcript_path,
            "chat_type": "local",
            "actor_id": store.cfg.identity.local_actor_id,
            "private": False,
            "memory_tool_name": "memory (MCP server: btw-memory_memory)",
            "search_tool_name": "session_search (MCP server: btw-memory_memory)",
            "policy_tool_name": "memory_policy (MCP server: btw-memory_memory)",
            "memory_tool_enabled": True,
        },
    )
    if not res.get("ok"):
        return {}
    snapshot = str(res["data"].get("snapshot") or "").strip()
    if not snapshot:
        return {}
    return {"injectSteps": [{"systemMessage": {"systemMessage": snapshot}}]}


def handle_agy_bind(store: MemoryStore, payload: dict[str, Any]) -> dict[str, Any]:
    """Handle Agy PreToolUse hook: inject one-time _binding into memory/session_search MCP calls."""
    tc = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    tname = str(tc.get("name") or "")
    targs = tc.get("args") if isinstance(tc.get("args"), dict) else {}

    logical_tool = ""
    is_lazy_wrapper = False

    if tname == "call_mcp_tool":
        srv = str(targs.get("ServerName") or "")
        inner_tool = str(targs.get("ToolName") or "")
        if ("btw-memory" in srv or "agent-memory" in srv) and inner_tool in ("memory", "session_search", "memory_policy"):
            logical_tool = inner_tool
            is_lazy_wrapper = True
    elif any(tag in tname for tag in ("btw-memory", "btw_memory", "agent-memory", "agent_memory")):
        if tname.endswith("_memory_policy") or tname == "memory_policy":
            logical_tool = "memory_policy"
        elif tname.endswith("_memory") or tname == "memory":
            logical_tool = "memory"
        elif tname.endswith("_session_search") or tname == "session_search":
            logical_tool = "session_search"

    if not logical_tool:
        return {"decision": "allow"}

    if _is_agy_private(payload):
        return {"decision": "allow"}

    try:
        project = _resolve_agy_project(store, payload)
    except ProjectResolutionError:
        return {"decision": "allow"}

    conv_id = str(payload.get("conversationId") or "").strip()
    transcript_path = str(payload.get("transcriptPath") or "").strip()

    token = issue_binding(
        store,
        host="agy",
        native_id=conv_id,
        project=project,
        tool_name=logical_tool,
        transcript_path=transcript_path,
        chat_type="local",
        actor_id=store.cfg.identity.local_actor_id,
    )

    if is_lazy_wrapper:
        inner_args = dict(targs.get("Arguments") or {}) if isinstance(targs.get("Arguments"), dict) else {}
        inner_args["_binding"] = token
        return {"decision": "allow", "overwrite": {"Arguments": inner_args}}
    return {"decision": "allow", "overwrite": {"_binding": token}}


def handle_agy_stop(store: MemoryStore, payload: dict[str, Any], *, spawn_worker: bool = True) -> dict[str, Any]:
    """Handle Agy Stop hook: archive delta only on clean completed user turns, never continue loop."""
    if _is_agy_private(payload):
        return {"decision": "stop"}

    fully_idle = bool(payload.get("fullyIdle"))
    term_reason = str(payload.get("terminationReason") or "")
    err_str = str(payload.get("error") or "").strip()
    cont_active = bool(payload.get("continuationActive"))

    if not fully_idle or term_reason != "NO_TOOL_CALL" or err_str or cont_active:
        store.log_metric(
            "agy_stop_ignored",
            fully_idle=fully_idle,
            termination_reason=term_reason,
            has_error=bool(err_str),
            continuation_active=cont_active,
        )
        return {"decision": "stop"}

    try:
        project = _resolve_agy_project(store, payload)
    except ProjectResolutionError as exc:
        store.log_metric("agy_stop_skipped", reason=exc.code)
        return {"decision": "stop"}

    conv_id = str(payload.get("conversationId") or "").strip()
    transcript_path = str(payload.get("transcriptPath") or "").strip()
    if not transcript_path:
        return {"decision": "stop"}

    store.ensure_initialized()
    sid = store.make_sid("agy", conv_id, project)
    prev_cursor: dict[str, Any] = {}
    with store.read_conn() as con:
        row = con.execute("SELECT cursor, purged FROM sessions WHERE id = ?", (sid,)).fetchone()
        if row is not None:
            if row["purged"]:
                return {"decision": "stop"}
            prev_cursor = _load_cursor(row["cursor"])

    delta = read_agy_transcript_delta(
        transcript_path,
        start_offset=int(prev_cursor.get("offset", 0)),
        last_step_index=int(prev_cursor.get("last_step_index", -1)),
        file_inode=prev_cursor.get("inode"),
    )
    if not delta.get("ok"):
        store.log_metric("agy_transcript_warn", sid=sid, reason=delta.get("reason"))
        return {"decision": "stop"}

    msgs = delta.get("messages") or []
    turn_key = str(delta.get("latest_user_turn_key") or "")

    # If the user turn was already synced before Stop (e.g. during live memory.put), still find latest user turn_key
    if not turn_key and msgs:
        for m in reversed(msgs):
            if m.get("turn_key"):
                turn_key = str(m["turn_key"])
                break
    if not turn_key and not msgs:
        return {"decision": "stop"}

    res = ingest_turn_settled(
        store,
        {
            "v": 1,
            "event": "turn_settled",
            "host": "agy",
            "session": conv_id,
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

    return {"decision": "stop"}


def spawn_background_worker(store: MemoryStore) -> None:
    """Spawn a detached worker process so hook returns immediately."""
    try:
        env = os.environ.copy()
        env["BTW_MEMORY_HOME"] = str(store.cfg.home)
        pkg_root = str(Path(__file__).resolve().parent.parent)
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{pkg_root}:{existing_pp}" if existing_pp else pkg_root
        subprocess.Popen(
            [sys.executable, "-m", "btw_memory.cli", "worker", "--once"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            env=env,
        )
    except OSError:
        pass


def spawn_background_consolidate(store: MemoryStore, project: str) -> None:
    """Spawn a detached lazy consolidation process so turn settlement stays non-blocking."""
    try:
        env = os.environ.copy()
        env["BTW_MEMORY_HOME"] = str(store.cfg.home)
        pkg_root = str(Path(__file__).resolve().parent.parent)
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{pkg_root}:{existing_pp}" if existing_pp else pkg_root
        since_h = max(24, int(store.cfg.review.auto_consolidate_interval_hours or 24))
        subprocess.Popen(
            [sys.executable, "-m", "btw_memory.cli", "consolidate", "--workspace", project, "--since-hours", str(since_h)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            env=env,
        )
    except OSError:
        pass
