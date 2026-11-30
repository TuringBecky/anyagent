"""CLI entrypoint (`memctl`) for operations, hooks, Pi bridge, worker, and stdio MCP."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import sys
from typing import Any

from . import __version__
from .agy_hook import handle_agy_bind, handle_agy_open, handle_agy_stop, spawn_background_worker
from .config import load_config
from .export import export_memory_view
from .ingest import ingest_external_source, ingest_turn_settled, render_snapshot, replay_pending_events, session_open
from .installer import SUPPORTED_HOSTS, install_host, setup_workspace, teardown_workspace, uninstall_host
from .mcp_server import StdioMcpServer
from .project import ProjectResolutionError, normalize_actor_id, resolve_context_id, resolve_project_root
from .review import consolidate_recent, review_status, run_worker_once
from .store import MemoryStore, check_fts5_trigram
from .tools import ToolContext, execute_memory_tool, execute_session_search


def _dump(obj: Any) -> None:
    sys.stdout.write(json.dumps(obj, indent=2, ensure_ascii=False) + "\n")


def _read_stdin_json() -> dict[str, Any]:
    raw = sys.stdin.read().strip()
    if not raw:
        return {}
    data = json.loads(raw)
    return data if isinstance(data, dict) else {}


def _cmd_init(store: MemoryStore, _args: argparse.Namespace) -> int:
    res = store.init_db(write_default_config=True)
    _dump({"ok": True, "data": res})
    return 0


def _cmd_doctor(store: MemoryStore, args: argparse.Namespace) -> int:
    fts_ok, fts_msg = check_fts5_trigram()
    db_exists = store.cfg.db_path.is_file()
    schema_version = 0
    sessions_count = 0
    messages_count = 0
    memories_count = 0
    history_count = 0
    last_cursors: list[dict[str, Any]] = []

    if db_exists:
        store.ensure_initialized()
        with store.read_conn() as con:
            schema_version = int(con.execute("PRAGMA user_version").fetchone()[0])
            sessions_count = int(con.execute("SELECT COUNT(*) FROM sessions").fetchone()[0])
            messages_count = int(con.execute("SELECT COUNT(*) FROM messages").fetchone()[0])
            memories_count = int(con.execute("SELECT COUNT(*) FROM memories WHERE value IS NOT NULL").fetchone()[0])
            if schema_version >= 2:
                history_count = int(con.execute("SELECT COUNT(*) FROM memory_history").fetchone()[0])
            rows = con.execute(
                "SELECT host, native_id, project, chat_type, context_id, cursor, updated_ms FROM sessions ORDER BY updated_ms DESC LIMIT 5"
            ).fetchall()
            last_cursors = [dict(r) for r in rows]

    ws = os.path.realpath(os.path.expanduser(args.workspace)) if args.workspace else ""
    pi_probe: dict[str, Any] = {
        "binary": shutil.which("pi") or str(Path.home() / ".npm-global/bin/pi"),
        "global_ext": (Path.home() / ".pi/agent/extensions/btw-memory/index.ts").is_file(),
        "workspace_ext": (Path(ws) / ".pi/extensions/btw-memory/index.ts").is_file() if ws else False,
    }
    agy_probe: dict[str, Any] = {
        "binary": shutil.which("agy") or str(Path.home() / ".local/bin/agy"),
        "workspace_plugin": (Path(ws) / ".agents/plugins/btw-memory/plugin.json").is_file() if ws else False,
        "workspace_hooks": (Path(ws) / ".agents/plugins/btw-memory/hooks.json").is_file() if ws else False,
        "workspace_mcp": (Path(ws) / ".agents/plugins/btw-memory/mcp_config.json").is_file() if ws else False,
    }

    pending_spools = len(list(store.cfg.pending_dir.glob("*.json"))) if store.cfg.pending_dir.is_dir() else 0
    rev_stat = review_status(store) if db_exists else {"enabled": store.cfg.review.enabled, "route": store.cfg.review.route}

    project_status: dict[str, Any] = {}
    if ws:
        try:
            project_status = {"workspace": ws, "resolved_project": resolve_project_root(ws, store.cfg)}
        except ProjectResolutionError as exc:
            project_status = {"workspace": ws, "error": exc.code, "message": exc.message}

    out = {
        "ok": fts_ok and db_exists and schema_version >= 1,
        "data": {
            "home": str(store.cfg.home),
            "db_path": str(store.cfg.db_path),
            "db_exists": db_exists,
            "schema_version": schema_version,
            "fts5_ok": fts_ok,
            "fts5": fts_msg,
            "counts": {
                "sessions": sessions_count,
                "messages": messages_count,
                "active_memories": memories_count,
                "history_entries": history_count,
            },
            "policies": {
                "mapped_channels": len(store.cfg.contexts.channels),
                "isolate_group_project_writes": store.cfg.contexts.isolate_group_project_writes,
                "privacy_deny_keywords": len(store.cfg.privacy.deny_keywords),
                "privacy_deny_patterns": len(store.cfg.privacy.deny_patterns),
            },
            "pending_spooled_events": pending_spools,
            "hosts": {"pi": pi_probe, "agy": agy_probe},
            "project_check": project_status,
            "last_cursors": last_cursors,
            "review": rev_stat,
        },
    }
    _dump(out)
    return 0 if out["ok"] else 1


def _cmd_context(store: MemoryStore, args: argparse.Namespace) -> int:
    try:
        project = resolve_project_root(args.workspace, store.cfg)
    except ProjectResolutionError as exc:
        _dump({"ok": False, "error": {"code": exc.code, "message": exc.message}})
        return 2
    res = render_snapshot(
        store,
        project=project,
        chat_type=args.chat_type,
        chat_id=args.chat_id,
        context_id=args.context,
        actor_id=args.actor or store.cfg.identity.local_actor_id,
    )
    if args.json:
        _dump({"ok": True, "data": res})
    else:
        sys.stdout.write(res["snapshot"] + "\n")
    return 0


def _cmd_search(store: MemoryStore, args: argparse.Namespace) -> int:
    try:
        project = resolve_project_root(args.workspace, store.cfg)
    except ProjectResolutionError as exc:
        _dump({"ok": False, "error": {"code": exc.code, "message": exc.message}})
        return 2
    ctx = ToolContext(
        host="cli",
        native_id="admin",
        project=project,
        chat_type=args.chat_type,
        chat_id=args.chat_id,
        context_id=args.context,
        actor_id=args.actor or store.cfg.identity.local_actor_id,
    )
    res = execute_session_search(store, ctx, {"query": args.query, "limit": args.limit, "context_id": args.context})
    _dump(res)
    return 0 if res.get("ok") else 1


def _cmd_ingest_source(store: MemoryStore, args: argparse.Namespace) -> int:
    raw = sys.stdin.read().strip()
    if not raw:
        _dump({"ok": False, "error": {"code": "EMPTY_INPUT", "message": "provide JSON object or NDJSON lines on stdin"}})
        return 2
    payloads: list[dict[str, Any]] = []
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            payloads = [parsed]
        elif isinstance(parsed, list):
            payloads = [p for p in parsed if isinstance(p, dict)]
    except json.JSONDecodeError:
        for line in raw.splitlines():
            s = line.strip()
            if not s:
                continue
            obj = json.loads(s)
            if isinstance(obj, dict):
                payloads.append(obj)

    results: list[dict[str, Any]] = []
    all_ok = True
    for p in payloads:
        r = ingest_external_source(store, p, workspace_override=args.workspace)
        results.append(r)
        if not r.get("ok"):
            all_ok = False
    out = results[0] if len(results) == 1 else {"ok": all_ok, "data": {"batches": len(results), "results": results}}
    _dump(out)
    return 0 if all_ok else 1


def _cmd_history(store: MemoryStore, args: argparse.Namespace) -> int:
    try:
        project = resolve_project_root(args.workspace, store.cfg)
    except ProjectResolutionError as exc:
        _dump({"ok": False, "error": {"code": exc.code, "message": exc.message}})
        return 2
    ctx = ToolContext(
        host="cli",
        native_id="admin",
        project=project,
        chat_type=args.chat_type,
        chat_id=args.chat_id,
        context_id=args.context,
        actor_id=args.actor or store.cfg.identity.local_actor_id,
    )
    res = execute_memory_tool(
        store,
        ctx,
        {"action": "history", "scope": args.scope, "key": args.key, "limit": args.limit},
    )
    _dump(res)
    return 0 if res.get("ok") else 1


def _cmd_export(store: MemoryStore, args: argparse.Namespace) -> int:
    try:
        project = resolve_project_root(args.workspace, store.cfg)
    except ProjectResolutionError as exc:
        _dump({"ok": False, "error": {"code": exc.code, "message": exc.message}})
        return 2
    res = export_memory_view(
        store,
        project=project,
        chat_type=args.chat_type,
        chat_id=args.chat_id,
        context_id=args.context,
        actor_id=args.actor or store.cfg.identity.local_actor_id,
        fmt=args.format,
        since_days=args.since_days,
        include_history=not args.no_history,
    )
    if args.output:
        out_path = Path(os.path.expanduser(args.output))
        out_path.parent.mkdir(parents=True, exist_ok=True)
        content = res["data"]["markdown"] if args.format == "markdown" else json.dumps(res["data"], indent=2, ensure_ascii=False) + "\n"
        out_path.write_text(content, encoding="utf-8")
        _dump({"ok": True, "data": {"written": str(out_path), "format": args.format}})
        return 0
    if args.format == "markdown":
        sys.stdout.write(res["data"]["markdown"])
    else:
        _dump(res)
    return 0


def _cmd_consolidate(store: MemoryStore, args: argparse.Namespace) -> int:
    try:
        project = resolve_project_root(args.workspace, store.cfg)
    except ProjectResolutionError as exc:
        _dump({"ok": False, "error": {"code": exc.code, "message": exc.message}})
        return 2
    res = consolidate_recent(
        store,
        project=project,
        context_id=args.context,
        since_hours=args.since_hours,
        reviewer_mode=args.reviewer,
    )
    _dump(res)
    return 0 if res.get("ok") else 1


def _cmd_review_status(store: MemoryStore, _args: argparse.Namespace) -> int:
    _dump({"ok": True, "data": review_status(store)})
    return 0


def _cmd_worker(store: MemoryStore, args: argparse.Namespace) -> int:
    replayed = replay_pending_events(store)
    res = run_worker_once(store, reviewer_mode=args.reviewer, max_jobs=args.max_jobs)
    res["replayed_pending"] = replayed
    _dump({"ok": True, "data": res})
    return 0


def _cmd_purge_session(store: MemoryStore, args: argparse.Namespace) -> int:
    try:
        project = resolve_project_root(args.workspace, store.cfg)
    except ProjectResolutionError as exc:
        _dump({"ok": False, "error": {"code": exc.code, "message": exc.message}})
        return 2
    res = store.purge_session(host=args.host, native_id=args.session, project=project)
    _dump(res)
    return 0


def _cmd_rebuild_fts(store: MemoryStore, _args: argparse.Namespace) -> int:
    store.ensure_initialized()
    _dump({"ok": True, "data": store.rebuild_fts()})
    return 0


def _parse_hosts_arg(raw: str) -> list[str]:
    hosts = [h.strip().lower() for h in raw.split(",") if h.strip()]
    invalid = [h for h in hosts if h not in SUPPORTED_HOSTS]
    if invalid:
        raise ValueError(f"unsupported host(s): {', '.join(invalid)} (supported: {', '.join(SUPPORTED_HOSTS)})")
    if not hosts:
        raise ValueError("at least one host is required")
    return list(dict.fromkeys(hosts))


def _cmd_setup(store: MemoryStore, args: argparse.Namespace) -> int:
    if args.apply and args.dry_run:
        _dump({"ok": False, "error": {"code": "INVALID_FLAGS", "message": "specify either --dry-run or --apply"}})
        return 2
    try:
        hosts = _parse_hosts_arg(args.hosts)
    except ValueError as exc:
        _dump({"ok": False, "error": {"code": "INVALID_HOSTS", "message": str(exc)}})
        return 2
    ws = None if args.global_install else args.workspace
    res = setup_workspace(store, hosts=hosts, workspace=ws, apply=bool(args.apply))
    _dump(res)
    return 0 if res.get("ok") else 1


def _cmd_teardown(store: MemoryStore, args: argparse.Namespace) -> int:
    if args.apply and args.dry_run:
        _dump({"ok": False, "error": {"code": "INVALID_FLAGS", "message": "specify either --dry-run or --apply"}})
        return 2
    try:
        hosts = _parse_hosts_arg(args.hosts)
    except ValueError as exc:
        _dump({"ok": False, "error": {"code": "INVALID_HOSTS", "message": str(exc)}})
        return 2
    ws = None if args.global_install else args.workspace
    res = teardown_workspace(store, hosts=hosts, workspace=ws, apply=bool(args.apply), purge_db=bool(args.purge_db))
    _dump(res)
    return 0 if res.get("ok") else 1


def _cmd_install(store: MemoryStore, args: argparse.Namespace) -> int:
    if args.apply and args.dry_run:
        _dump({"ok": False, "error": {"code": "INVALID_FLAGS", "message": "specify either --dry-run or --apply"}})
        return 2
    res = install_host(store, host=args.host, workspace=args.workspace, apply=bool(args.apply))
    _dump(res)
    return 0 if res.get("ok") else 1


def _cmd_uninstall(store: MemoryStore, args: argparse.Namespace) -> int:
    res = uninstall_host(
        store,
        host=args.host,
        workspace=args.workspace,
        apply=bool(args.apply),
        purge_db=bool(args.purge_db),
    )
    _dump(res)
    return 0 if res.get("ok") else 1


def _cmd_hook_agy(store: MemoryStore, args: argparse.Namespace) -> int:
    try:
        payload = _read_stdin_json()
        if args.event == "open":
            out = handle_agy_open(store, payload)
        elif args.event == "bind":
            out = handle_agy_bind(store, payload)
        elif args.event == "stop":
            out = handle_agy_stop(store, payload, spawn_worker=not args.no_spawn_worker)
        else:
            out = {}
    except Exception as exc:
        store.log_metric("agy_hook_error", event=args.event, error=type(exc).__name__)
        out = {"decision": "stop"} if args.event == "stop" else ({"decision": "allow"} if args.event == "bind" else {})
    sys.stdout.write(json.dumps(out, ensure_ascii=False))
    sys.stdout.flush()
    return 0


def _cmd_bridge(store: MemoryStore, args: argparse.Namespace) -> int:
    """JSON stdin/stdout bridge for host extensions (e.g. Pi 1.7.0 TypeScript extension)."""
    try:
        payload = _read_stdin_json()
        if args.action == "open":
            res = session_open(store, payload)
        elif args.action == "ingest":
            res = ingest_turn_settled(store, payload)
            if not args.no_spawn_worker and res.get("ok") and res.get("data", {}).get("enqueued_review"):
                spawn_background_worker(store)
        elif args.action == "tool":
            tool_name = str(payload.get("tool") or "")
            tool_args = payload.get("args") if isinstance(payload.get("args"), dict) else {}
            ctx_raw = payload.get("context") if isinstance(payload.get("context"), dict) else {}
            if ctx_raw.get("private") is not False:
                res = {"ok": False, "error": {"code": "PRIVATE_SESSION", "message": "private or unknown session state"}}
            else:
                try:
                    project = resolve_project_root(str(ctx_raw.get("workspace") or ""), store.cfg)
                except ProjectResolutionError as exc:
                    res = {"ok": False, "error": {"code": exc.code, "message": exc.message}}
                else:
                    live_msgs = tuple(ctx_raw.get("live_messages") or ())
                    chat_type = str(ctx_raw.get("chat_type") or "local")
                    chat_id = str(ctx_raw.get("chat_id") or "")
                    context_id = resolve_context_id(
                        store.cfg,
                        chat_id=chat_id,
                        explicit_context_id=str(ctx_raw.get("context_id") or ""),
                    )
                    actor_id = (
                        ""
                        if chat_type == "group"
                        else normalize_actor_id(
                            store.cfg,
                            host_chat_type=chat_type,
                            open_id=str(ctx_raw.get("sender_open_id") or ""),
                            email=str(ctx_raw.get("sender_email") or ""),
                            raw_actor=str(ctx_raw.get("actor_id") or ""),
                        )
                    )
                    ctx = ToolContext(
                        host=str(ctx_raw.get("host") or ""),
                        native_id=str(ctx_raw.get("session") or ""),
                        project=project,
                        chat_type=chat_type,
                        chat_id=chat_id,
                        context_id=context_id,
                        actor_id=actor_id,
                        private=False,
                        live_messages=live_msgs,
                        current_turn_key=str(ctx_raw.get("turn_key") or "") or None,
                    )
                    if tool_name == "memory":
                        res = execute_memory_tool(store, ctx, tool_args)
                    elif tool_name == "session_search":
                        res = execute_session_search(store, ctx, tool_args)
                    else:
                        res = {"ok": False, "error": {"code": "UNKNOWN_TOOL", "message": f"unknown tool: {tool_name}"}}
        else:
            res = {"ok": False, "error": {"code": "INVALID_ACTION", "message": f"unknown bridge action: {args.action}"}}
    except Exception as exc:
        store.log_metric("bridge_error", action=args.action, error=type(exc).__name__)
        res = {"ok": False, "error": {"code": "INTERNAL_ERROR", "message": str(exc)}}
    sys.stdout.write(json.dumps(res, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0 if res.get("ok") else 1


def _cmd_mcp_stdio(store: MemoryStore, args: argparse.Namespace) -> int:
    srv = StdioMcpServer(store, pinned_workspace=args.workspace)
    return srv.serve_stdio()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="btw-memory", description="Cross-Agent CLI automatic memory controller")
    p.add_argument("--version", action="version", version=f"btw-memory {__version__}")
    p.add_argument("--home", default=None, help="Override BTW_MEMORY_HOME")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp_init = sub.add_parser("init", help="Initialize database and default config")
    sp_init.set_defaults(func=_cmd_init)

    sp_doc = sub.add_parser("doctor", help="Inspect schema, FTS5, host adapters, cursors, and review queue")
    sp_doc.add_argument("--workspace", default=".", help="Workspace path to inspect (default: current directory)")
    sp_doc.set_defaults(func=_cmd_doctor)

    sp_ctx = sub.add_parser("context", help="Render opening memory snapshot for a workspace")
    sp_ctx.add_argument("--workspace", default=".", help="Workspace path (default: current directory)")
    sp_ctx.add_argument("--chat-type", default="local", choices=["local", "p2p", "group"])
    sp_ctx.add_argument("--chat-id", default="")
    sp_ctx.add_argument("--context", default="", help="Optional logical context ID")
    sp_ctx.add_argument("--actor", default="")
    sp_ctx.add_argument("--json", action="store_true")
    sp_ctx.set_defaults(func=_cmd_context)

    sp_search = sub.add_parser("search", help="Search archived history for a workspace")
    sp_search.add_argument("--workspace", default=".", help="Workspace path (default: current directory)")
    sp_search.add_argument("--query", required=True)
    sp_search.add_argument("--limit", type=int, default=5)
    sp_search.add_argument("--chat-type", default="local", choices=["local", "p2p", "group"])
    sp_search.add_argument("--chat-id", default="")
    sp_search.add_argument("--context", default="", help="Optional logical context filter")
    sp_search.add_argument("--actor", default="")
    sp_search.set_defaults(func=_cmd_search)

    sp_ext = sub.add_parser("ingest-source", help="Ingest external evidence feeds (JSON/NDJSON on stdin) into SQLite + FTS5")
    sp_ext.add_argument("--workspace", default=".", help="Workspace path (default: current directory)")
    sp_ext.set_defaults(func=_cmd_ingest_source)

    sp_hist = sub.add_parser("history", help="Inspect active/superseded/forgotten memory revision history")
    sp_hist.add_argument("--workspace", default=".", help="Workspace path (default: current directory)")
    sp_hist.add_argument("--scope", default="project", choices=["user", "project", "context", "chat"])
    sp_hist.add_argument("--key", default="")
    sp_hist.add_argument("--limit", type=int, default=20)
    sp_hist.add_argument("--chat-type", default="local", choices=["local", "p2p", "group"])
    sp_hist.add_argument("--chat-id", default="")
    sp_hist.add_argument("--context", default="")
    sp_hist.add_argument("--actor", default="")
    sp_hist.set_defaults(func=_cmd_history)

    sp_exp = sub.add_parser("export", help="Export read-only Markdown or JSON memory & history view from SQLite")
    sp_exp.add_argument("--workspace", default=".", help="Workspace path (default: current directory)")
    sp_exp.add_argument("--format", default="markdown", choices=["markdown", "json"])
    sp_exp.add_argument("--chat-type", default="local", choices=["local", "p2p", "group"])
    sp_exp.add_argument("--chat-id", default="")
    sp_exp.add_argument("--context", default="")
    sp_exp.add_argument("--actor", default="")
    sp_exp.add_argument("--since-days", type=int, default=0, help="Include recent archived events from last N days")
    sp_exp.add_argument("--no-history", action="store_true", help="Exclude superseded/forgotten history section")
    sp_exp.add_argument("--output", default="", help="Optional output file path (stdout if omitted)")
    sp_exp.set_defaults(func=_cmd_export)

    sp_cons = sub.add_parser("consolidate", help="Run scheduled/on-demand consolidation over recent messages and external sources")
    sp_cons.add_argument("--workspace", default=".", help="Workspace path (default: current directory)")
    sp_cons.add_argument("--context", default="", help="Optional logical context filter")
    sp_cons.add_argument("--since-hours", type=int, default=24, help="Lookback window in hours (default: 24)")
    sp_cons.add_argument("--reviewer", default="auto", choices=["auto", "fake", "explicit_http"])
    sp_cons.set_defaults(func=_cmd_consolidate)

    sp_rev = sub.add_parser("review", help="Review queue inspection")
    rev_sub = sp_rev.add_subparsers(dest="review_cmd", required=True)
    sp_rev_status = rev_sub.add_parser("status", help="Show review job counts and route status")
    sp_rev_status.set_defaults(func=_cmd_review_status)

    sp_worker = sub.add_parser("worker", help="Run background review worker")
    sp_worker.add_argument("--once", action="store_true", required=True, help="Process available queued jobs once and exit")
    sp_worker.add_argument("--reviewer", default="auto", choices=["auto", "fake", "explicit_http"])
    sp_worker.add_argument("--max-jobs", type=int, default=10)
    sp_worker.set_defaults(func=_cmd_worker)

    sp_purge = sub.add_parser("purge-session", help="Delete archived session messages, FTS index, and sole-source memories")
    sp_purge.add_argument("--host", required=True)
    sp_purge.add_argument("--session", required=True)
    sp_purge.add_argument("--workspace", default=".", help="Workspace path (default: current directory)")
    sp_purge.set_defaults(func=_cmd_purge_session)

    sp_rebuild = sub.add_parser("rebuild-fts", help="Rebuild FTS5 trigram index from messages table")
    sp_rebuild.set_defaults(func=_cmd_rebuild_fts)

    sp_setup = sub.add_parser("setup", help="One-command bootstrap: init DB/config + .gitignore + install host adapters")
    sp_setup.add_argument("--hosts", default="pi,agy", help="Comma-separated hosts to install (default: pi,agy)")
    sp_setup.add_argument("--workspace", default=".", help="Target workspace directory (default: current directory)")
    sp_setup.add_argument("--global", dest="global_install", action="store_true", help="Install globally for current OS user instead of workspace-scoped")
    sp_setup.add_argument("--local-db", action="store_true", help="Store database in <workspace>/.btw-memory/ (default for workspace setup)")
    sp_setup.add_argument("--shared-db", action="store_true", help="Use shared ~/.btw-memory/ even for workspace-scoped adapters")
    sp_setup.add_argument("--dry-run", action="store_true")
    sp_setup.add_argument("--apply", action="store_true")
    sp_setup.set_defaults(func=_cmd_setup)

    sp_tear = sub.add_parser("teardown", help="One-command uninstall of host adapters (preserves state.db unless --purge-db)")
    sp_tear.add_argument("--hosts", default="pi,agy", help="Comma-separated hosts to remove (default: pi,agy)")
    sp_tear.add_argument("--workspace", default=".", help="Target workspace directory (default: current directory)")
    sp_tear.add_argument("--global", dest="global_install", action="store_true", help="Uninstall global adapters instead of workspace-scoped")
    sp_tear.add_argument("--purge-db", action="store_true", help="Also delete SQLite state.db")
    sp_tear.add_argument("--dry-run", action="store_true")
    sp_tear.add_argument("--apply", action="store_true")
    sp_tear.set_defaults(func=_cmd_teardown)

    sp_inst = sub.add_parser("install", help="Install Pi or Agy adapter (dry-run by default)")
    sp_inst.add_argument("--host", required=True, choices=["pi", "agy"])
    sp_inst.add_argument("--workspace", default=None, help="Install scoped to a specific workspace (recommended for bots)")
    sp_inst.add_argument("--dry-run", action="store_true")
    sp_inst.add_argument("--apply", action="store_true")
    sp_inst.set_defaults(func=_cmd_install)

    sp_uninst = sub.add_parser("uninstall", help="Uninstall Pi or Agy adapter (preserves state.db unless --purge-db)")
    sp_uninst.add_argument("--host", required=True, choices=["pi", "agy"])
    sp_uninst.add_argument("--workspace", default=None)
    sp_uninst.add_argument("--dry-run", action="store_true")
    sp_uninst.add_argument("--apply", action="store_true")
    sp_uninst.add_argument("--purge-db", action="store_true")
    sp_uninst.set_defaults(func=_cmd_uninstall)

    sp_hook = sub.add_parser("hook", help="Host lifecycle hook entrypoint")
    hook_sub = sp_hook.add_subparsers(dest="hook_host", required=True)
    sp_hook_agy = hook_sub.add_parser("agy", help="Agy 1.5.20 hook translator")
    sp_hook_agy.add_argument("event", choices=["open", "bind", "stop"])
    sp_hook_agy.add_argument("--no-spawn-worker", action="store_true")
    sp_hook_agy.set_defaults(func=_cmd_hook_agy)

    sp_bridge = sub.add_parser("bridge", help="Host extension stdin/stdout JSON bridge")
    sp_bridge.add_argument("action", choices=["open", "ingest", "tool"])
    sp_bridge.add_argument("--no-spawn-worker", action="store_true")
    sp_bridge.set_defaults(func=_cmd_bridge)

    sp_mcp = sub.add_parser("mcp", help="MCP server transport")
    mcp_sub = sp_mcp.add_subparsers(dest="transport", required=True)
    sp_mcp_stdio = mcp_sub.add_parser("stdio", help="Serve memory & session_search over stdio JSON-RPC 2.0")
    sp_mcp_stdio.add_argument("--workspace", default=None, help="Optional pinned workspace root for hard process-level isolation")
    sp_mcp_stdio.set_defaults(func=_cmd_mcp_stdio)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    ws = None if getattr(args, "global_install", False) else getattr(args, "workspace", None)
    home_override = args.home
    if args.cmd == "setup" and not home_override and not getattr(args, "global_install", False) and not getattr(args, "shared_db", False) and ws:
        # Workspace setup defaults to per-workspace isolated <workspace>/.btw-memory/
        home_override = str(Path(os.path.realpath(os.path.expanduser(ws))) / ".btw-memory")
    cfg = load_config(home_override, workspace=ws)
    store = MemoryStore(cfg)
    return int(args.func(store, args))


if __name__ == "__main__":
    raise SystemExit(main())
