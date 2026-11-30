"""Safe, reversible dry-run/apply installer, uninstaller, and workspace setup for Pi and Agy."""

from __future__ import annotations

from importlib import resources
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import Any

from .store import MemoryStore


SUPPORTED_HOSTS = ("pi", "agy", "traecli")
_TRAE_TOML_START = "# >>> btw-memory managed MCP >>>"
_TRAE_TOML_END = "# <<< btw-memory managed MCP <<<"


def repo_root() -> Path:
    return Path(__file__).resolve().parent.parent.parent


def memctl_bin_path() -> str:
    env_bin = (os.environ.get("BTW_MEMORY_BIN") or os.environ.get("AGENT_MEMORY_BIN") or "").strip()
    if env_bin:
        return os.path.realpath(os.path.expanduser(env_bin))
    argv0 = sys.argv[0] if sys.argv else ""
    if argv0 and Path(argv0).name in ("btw-memory", "memctl") and os.path.isfile(argv0) and os.access(argv0, os.X_OK):
        return os.path.abspath(argv0)
    local_bin = repo_root() / "bin" / "btw-memory"
    if local_bin.is_file() and os.access(local_bin, os.X_OK):
        return os.path.realpath(local_bin)
    for name in ("btw-memory", "memctl"):
        found = shutil.which(name)
        if found:
            return os.path.abspath(found)
    return os.path.realpath(local_bin)


def _read_pi_adapter_template() -> str:
    try:
        ref = resources.files("btw_memory").joinpath("adapters", "pi", "index.ts")
        if ref.is_file():
            return ref.read_text(encoding="utf-8")
    except Exception:
        pass
    pkg_dir = Path(__file__).resolve().parent
    for candidate in (pkg_dir / "adapters" / "pi" / "index.ts", repo_root() / "adapters" / "pi" / "index.ts"):
        if candidate.is_file():
            return candidate.read_text(encoding="utf-8")
    raise FileNotFoundError("Pi adapter template index.ts not found")


def _backup_file(path: Path) -> str | None:
    if not path.exists():
        return None
    ts = int(time.time())
    bak = path.with_name(f"{path.name}.bak.{ts}")
    shutil.copy2(path, bak)
    return str(bak)


def _render_pi_extension(memctl_bin: str, memory_home: str, pinned_workspace: str) -> str:
    tpl = _read_pi_adapter_template()
    return (
        tpl.replace("__BTW_MEMORY_BIN__", json.dumps(memctl_bin))
        .replace("__BTW_MEMORY_HOME__", json.dumps(memory_home))
        .replace("__PINNED_WORKSPACE__", json.dumps(pinned_workspace))
    )


def _build_agy_plugin_files(memctl_bin: str, memory_home: str, pinned_workspace: str) -> dict[str, str]:
    home_flag = f"--home {json.dumps(memory_home)} " if memory_home else ""
    plugin_json = json.dumps({"name": "btw-memory"}, indent=2, ensure_ascii=False) + "\n"
    hooks_json = (
        json.dumps(
            {
                "btw-memory": {
                    "SessionStart": [
                        {
                            "type": "command",
                            "command": f"{json.dumps(memctl_bin)} {home_flag}hook agy open",
                            "timeout": 10,
                        }
                    ],
                    "PreToolUse": [
                        {
                            "matcher": "call_mcp_tool|mcp_btw.*memory.*",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": f"{json.dumps(memctl_bin)} {home_flag}hook agy bind",
                                    "timeout": 10,
                                }
                            ],
                        }
                    ],
                    "Stop": [
                        {
                            "type": "command",
                            "command": f"{json.dumps(memctl_bin)} {home_flag}hook agy stop",
                            "timeout": 15,
                        }
                    ],
                }
            },
            indent=2,
            ensure_ascii=False,
        )
        + "\n"
    )
    mcp_args: list[str] = []
    if memory_home:
        mcp_args.extend(["--home", memory_home])
    mcp_args.extend(["mcp", "stdio"])
    if pinned_workspace:
        mcp_args.extend(["--workspace", pinned_workspace])
    mcp_entry: dict[str, Any] = {
        "command": memctl_bin,
        "args": mcp_args,
    }
    if memory_home:
        mcp_entry["env"] = {"BTW_MEMORY_HOME": memory_home}
    mcp_json = json.dumps({"mcpServers": {"memory": mcp_entry}}, indent=2, ensure_ascii=False) + "\n"
    return {
        "plugin.json": plugin_json,
        "hooks.json": hooks_json,
        "mcp_config.json": mcp_json,
    }


def _trae_home() -> Path:
    env_home = (os.environ.get("TRAE_HOME") or "").strip()
    if env_home:
        return Path(os.path.realpath(os.path.expanduser(env_home)))
    return Path.home() / ".trae"


def _build_traecli_hook_entries(memctl_bin: str, memory_home: str) -> dict[str, list[dict[str, Any]]]:
    home_flag = f"--home {json.dumps(memory_home)} " if memory_home else ""
    return {
        "SessionStart": [
            {
                "hooks": [
                    {
                        "type": "command",
                        "command": f"{json.dumps(memctl_bin)} {home_flag}hook traecli open",
                        "timeout": 10,
                    }
                ]
            }
        ],
        "PreToolUse": [
            {
                "matcher": "^mcp__(btw[-_]memory|agent[-_]memory)__(memory|session_search|memory_policy)$",
                "hooks": [
                    {
                        "type": "command",
                        "command": f"{json.dumps(memctl_bin)} {home_flag}hook traecli bind",
                        "timeout": 10,
                    }
                ],
            }
        ],
        "Stop": [
            {
                "hooks": [
                    {
                        "type": "command",
                        "command": f"{json.dumps(memctl_bin)} {home_flag}hook traecli stop",
                        "timeout": 15,
                    }
                ]
            }
        ],
    }


def _is_btw_traecli_hook_group(group: Any) -> bool:
    if not isinstance(group, dict):
        return False
    inner = group.get("hooks")
    if isinstance(inner, list):
        for h in inner:
            if isinstance(h, dict):
                cmd = str(h.get("command") or "")
                if "hook traecli " in cmd and any(t in cmd for t in ("btw-memory", "btw_memory", "memctl")):
                    return True
    cmd_top = str(group.get("command") or "")
    return "hook traecli " in cmd_top and any(t in cmd_top for t in ("btw-memory", "btw_memory", "memctl"))


def _merge_traecli_hooks(existing: dict[str, Any], new_events: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    merged = dict(existing) if isinstance(existing, dict) else {}
    hooks_map = dict(merged.get("hooks") or {}) if isinstance(merged.get("hooks"), dict) else {}
    for ev_name, entries in new_events.items():
        cur_list = hooks_map.get(ev_name)
        kept = [g for g in cur_list if not _is_btw_traecli_hook_group(g)] if isinstance(cur_list, list) else []
        hooks_map[ev_name] = kept + list(entries)
    merged["hooks"] = hooks_map
    return merged


def _remove_traecli_hooks(existing: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    if not isinstance(existing, dict) or not isinstance(existing.get("hooks"), dict):
        return existing, False
    merged = dict(existing)
    hooks_map = dict(merged["hooks"])
    changed = False
    for ev_name in list(hooks_map.keys()):
        cur_list = hooks_map[ev_name]
        if not isinstance(cur_list, list):
            continue
        kept = [g for g in cur_list if not _is_btw_traecli_hook_group(g)]
        if len(kept) != len(cur_list):
            changed = True
            if kept:
                hooks_map[ev_name] = kept
            else:
                del hooks_map[ev_name]
    merged["hooks"] = hooks_map
    return merged, changed


def _build_mcp_entry(memctl_bin: str, memory_home: str, pinned_workspace: str) -> dict[str, Any]:
    mcp_args: list[str] = []
    if memory_home:
        mcp_args.extend(["--home", memory_home])
    mcp_args.extend(["mcp", "stdio"])
    if pinned_workspace:
        mcp_args.extend(["--workspace", pinned_workspace])
    entry: dict[str, Any] = {"command": memctl_bin, "args": mcp_args}
    if memory_home:
        entry["env"] = {"BTW_MEMORY_HOME": memory_home}
    return entry


def _render_traecli_toml_mcp_block(entry: dict[str, Any]) -> str:
    lines = [
        _TRAE_TOML_START,
        "[mcp_servers.btw-memory]",
        f"command = {json.dumps(entry['command'])}",
        "args = [" + ", ".join(json.dumps(a) for a in entry["args"]) + "]",
    ]
    env_map = entry.get("env")
    if isinstance(env_map, dict) and env_map:
        pairs = ", ".join(f"{k} = {json.dumps(str(v))}" for k, v in env_map.items())
        lines.append(f"env = {{ {pairs} }}")
    lines.append(_TRAE_TOML_END)
    return "\n".join(lines) + "\n"


def _strip_traecli_toml_mcp_block(text: str) -> tuple[str, bool]:
    changed = False
    # 1. Strip marker-delimited block
    marker_re = re.compile(
        rf"(?m)^\n?{re.escape(_TRAE_TOML_START)}\n.*?^{re.escape(_TRAE_TOML_END)}\n?",
        re.DOTALL,
    )
    new_text, n = marker_re.subn("", text)
    if n > 0:
        changed = True
        text = new_text
    # 2. Strip any unmanaged [mcp_servers.btw-memory] (or quoted) table up to next [section]
    sec_re = re.compile(r'(?ms)^\[mcp_servers\.(?:"btw-memory"|btw-memory)\]\s*\n.*?(?=^\[|\Z)')
    new_text, n2 = sec_re.subn("", text)
    if n2 > 0:
        changed = True
        text = new_text
    return text, changed


def _upsert_traecli_toml_mcp(existing_text: str, entry: dict[str, Any]) -> str:
    cleaned, _ = _strip_traecli_toml_mcp_block(existing_text)
    cleaned = cleaned.rstrip()
    block = _render_traecli_toml_mcp_block(entry)
    return (cleaned + "\n\n" + block) if cleaned else block


def install_host(
    store: MemoryStore,
    *,
    host: str,
    workspace: str | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    memctl_bin = memctl_bin_path()
    memory_home = str(store.cfg.home)
    ws_real = os.path.realpath(os.path.expanduser(workspace)) if workspace else ""

    planned: list[dict[str, Any]] = []

    if host == "pi":
        if ws_real:
            target = Path(ws_real) / ".pi" / "extensions" / "btw-memory" / "index.ts"
        else:
            target = Path.home() / ".pi" / "agent" / "extensions" / "btw-memory" / "index.ts"
        content = _render_pi_extension(memctl_bin, memory_home, ws_real)
        action = "update" if target.exists() else "create"
        planned.append({"path": str(target), "action": action, "bytes": len(content.encode("utf-8"))})
        if apply:
            target.parent.mkdir(parents=True, exist_ok=True)
            bak = _backup_file(target)
            target.write_text(content, encoding="utf-8")
            planned[-1]["backup"] = bak
    elif host == "agy":
        if ws_real:
            plugin_dir = Path(ws_real) / ".agents" / "plugins" / "btw-memory"
            files = _build_agy_plugin_files(memctl_bin, memory_home, ws_real)
            for name, content in files.items():
                target = plugin_dir / name
                action = "update" if target.exists() else "create"
                planned.append({"path": str(target), "action": action, "bytes": len(content.encode("utf-8"))})
                if apply:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    bak = _backup_file(target)
                    target.write_text(content, encoding="utf-8")
                    planned[-1]["backup"] = bak
        else:
            gdir = Path.home() / ".gemini" / "config"
            files = _build_agy_plugin_files(memctl_bin, memory_home, "")
            hooks_target = gdir / "hooks.json"
            mcp_target = gdir / "mcp_config.json"

            new_hooks = json.loads(files["hooks.json"])
            existing_hooks = json.loads(hooks_target.read_text(encoding="utf-8")) if hooks_target.is_file() else {}
            merged_hooks = dict(existing_hooks)
            merged_hooks["btw-memory"] = new_hooks["btw-memory"]
            planned.append({"path": str(hooks_target), "action": "merge_key:btw-memory"})

            new_mcp = json.loads(files["mcp_config.json"])
            existing_mcp = json.loads(mcp_target.read_text(encoding="utf-8")) if mcp_target.is_file() else {}
            merged_mcp = dict(existing_mcp)
            servers = dict(merged_mcp.get("mcpServers") or {})
            servers["btw-memory"] = new_mcp["mcpServers"]["memory"]
            merged_mcp["mcpServers"] = servers
            planned.append({"path": str(mcp_target), "action": "merge_key:mcpServers.btw-memory"})

            if apply:
                gdir.mkdir(parents=True, exist_ok=True)
                planned[0]["backup"] = _backup_file(hooks_target)
                hooks_target.write_text(json.dumps(merged_hooks, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                planned[1]["backup"] = _backup_file(mcp_target)
                mcp_target.write_text(json.dumps(merged_mcp, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    elif host == "traecli":
        trae_base = (Path(ws_real) / ".trae") if ws_real else _trae_home()
        hooks_target = trae_base / "cli" / "hooks.json"
        new_hooks = _build_traecli_hook_entries(memctl_bin, memory_home)
        existing_hooks = json.loads(hooks_target.read_text(encoding="utf-8")) if hooks_target.is_file() else {}
        merged_hooks = _merge_traecli_hooks(existing_hooks, new_hooks)
        planned.append({"path": str(hooks_target), "action": "merge_hooks:btw-memory"})

        mcp_entry = _build_mcp_entry(memctl_bin, memory_home, ws_real)
        if ws_real:
            mcp_target = trae_base / "mcp.json"
            existing_mcp = json.loads(mcp_target.read_text(encoding="utf-8")) if mcp_target.is_file() else {}
            merged_mcp = dict(existing_mcp) if isinstance(existing_mcp, dict) else {}
            servers = dict(merged_mcp.get("mcpServers") or {}) if isinstance(merged_mcp.get("mcpServers"), dict) else {}
            servers["btw-memory"] = mcp_entry
            merged_mcp["mcpServers"] = servers
            planned.append({"path": str(mcp_target), "action": "merge_key:mcpServers.btw-memory"})
            if apply:
                hooks_target.parent.mkdir(parents=True, exist_ok=True)
                planned[0]["backup"] = _backup_file(hooks_target)
                hooks_target.write_text(json.dumps(merged_hooks, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                mcp_target.parent.mkdir(parents=True, exist_ok=True)
                planned[1]["backup"] = _backup_file(mcp_target)
                mcp_target.write_text(json.dumps(merged_mcp, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        else:
            toml_target = trae_base / "traecli.toml"
            existing_toml = toml_target.read_text(encoding="utf-8") if toml_target.is_file() else ""
            updated_toml = _upsert_traecli_toml_mcp(existing_toml, mcp_entry)
            planned.append({"path": str(toml_target), "action": "merge_section:mcp_servers.btw-memory"})
            if apply:
                hooks_target.parent.mkdir(parents=True, exist_ok=True)
                planned[0]["backup"] = _backup_file(hooks_target)
                hooks_target.write_text(json.dumps(merged_hooks, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                toml_target.parent.mkdir(parents=True, exist_ok=True)
                planned[1]["backup"] = _backup_file(toml_target)
                toml_target.write_text(updated_toml, encoding="utf-8")
    else:
        return {"ok": False, "error": {"code": "UNSUPPORTED_HOST", "message": f"unsupported host: {host}"}}

    return {
        "ok": True,
        "data": {
            "host": host,
            "mode": "apply" if apply else "dry_run",
            "workspace": ws_real or "global",
            "memory_home": memory_home,
            "changes": planned,
        },
    }


def uninstall_host(
    store: MemoryStore,
    *,
    host: str,
    workspace: str | None = None,
    apply: bool = False,
    purge_db: bool = False,
) -> dict[str, Any]:
    ws_real = os.path.realpath(os.path.expanduser(workspace)) if workspace else ""
    planned: list[dict[str, Any]] = []

    if host == "pi":
        target_dir = (
            Path(ws_real) / ".pi" / "extensions" / "btw-memory"
            if ws_real
            else Path.home() / ".pi" / "agent" / "extensions" / "btw-memory"
        )
        if target_dir.exists():
            planned.append({"path": str(target_dir), "action": "remove_dir"})
            if apply:
                shutil.rmtree(target_dir)
    elif host == "agy":
        if ws_real:
            plugin_dir = Path(ws_real) / ".agents" / "plugins" / "btw-memory"
            if plugin_dir.exists():
                planned.append({"path": str(plugin_dir), "action": "remove_dir"})
                if apply:
                    shutil.rmtree(plugin_dir)
        else:
            gdir = Path.home() / ".gemini" / "config"
            hooks_target = gdir / "hooks.json"
            if hooks_target.is_file():
                data = json.loads(hooks_target.read_text(encoding="utf-8"))
                if "btw-memory" in data:
                    planned.append({"path": str(hooks_target), "action": "remove_key:btw-memory"})
                    if apply:
                        _backup_file(hooks_target)
                        del data["btw-memory"]
                        hooks_target.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            mcp_target = gdir / "mcp_config.json"
            if mcp_target.is_file():
                data = json.loads(mcp_target.read_text(encoding="utf-8"))
                servers = data.get("mcpServers") if isinstance(data.get("mcpServers"), dict) else {}
                if "btw-memory" in servers:
                    planned.append({"path": str(mcp_target), "action": "remove_key:mcpServers.btw-memory"})
                    if apply:
                        _backup_file(mcp_target)
                        del servers["btw-memory"]
                        mcp_target.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    elif host == "traecli":
        trae_base = (Path(ws_real) / ".trae") if ws_real else _trae_home()
        hooks_target = trae_base / "cli" / "hooks.json"
        if hooks_target.is_file():
            existing_hooks = json.loads(hooks_target.read_text(encoding="utf-8"))
            cleaned_hooks, changed = _remove_traecli_hooks(existing_hooks)
            if changed:
                remove_file = not cleaned_hooks.get("hooks") and set(cleaned_hooks.keys()) <= {"hooks"}
                planned.append({"path": str(hooks_target), "action": "remove_file" if remove_file else "remove_hooks:btw-memory"})
                if apply:
                    if remove_file:
                        hooks_target.unlink(missing_ok=True)
                    else:
                        _backup_file(hooks_target)
                        hooks_target.write_text(json.dumps(cleaned_hooks, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        if ws_real:
            mcp_target = trae_base / "mcp.json"
            if mcp_target.is_file():
                data = json.loads(mcp_target.read_text(encoding="utf-8"))
                servers = data.get("mcpServers") if isinstance(data.get("mcpServers"), dict) else {}
                if "btw-memory" in servers:
                    remaining = {k: v for k, v in servers.items() if k != "btw-memory"}
                    remove_file = not remaining and set(data.keys()) <= {"mcpServers"}
                    planned.append({"path": str(mcp_target), "action": "remove_file" if remove_file else "remove_key:mcpServers.btw-memory"})
                    if apply:
                        if remove_file:
                            mcp_target.unlink(missing_ok=True)
                        else:
                            _backup_file(mcp_target)
                            data["mcpServers"] = remaining
                            mcp_target.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        else:
            toml_target = trae_base / "traecli.toml"
            if toml_target.is_file():
                raw_toml = toml_target.read_text(encoding="utf-8")
                cleaned_toml, changed = _strip_traecli_toml_mcp_block(raw_toml)
                if changed:
                    planned.append({"path": str(toml_target), "action": "remove_section:mcp_servers.btw-memory"})
                    if apply:
                        _backup_file(toml_target)
                        cleaned_out = cleaned_toml.rstrip()
                        toml_target.write_text((cleaned_out + "\n") if cleaned_out else "", encoding="utf-8")
    else:
        return {"ok": False, "error": {"code": "UNSUPPORTED_HOST", "message": f"unsupported host: {host}"}}

    if purge_db and store.cfg.db_path.exists():
        planned.append({"path": str(store.cfg.db_path), "action": "remove_db"})
        if apply:
            for suffix in ("", "-wal", "-shm"):
                p = Path(str(store.cfg.db_path) + suffix)
                p.unlink(missing_ok=True)

    return {
        "ok": True,
        "data": {
            "host": host,
            "mode": "apply" if apply else "dry_run",
            "workspace": ws_real or "global",
            "db_preserved": not purge_db,
            "changes": planned,
        },
    }


def _ensure_gitignore_entry(ws_root: Path, entry: str, *, apply: bool) -> dict[str, Any] | None:
    if not (ws_root / ".git").exists():
        return None
    gi = ws_root / ".gitignore"
    existing = gi.read_text(encoding="utf-8") if gi.is_file() else ""
    lines = [l.strip() for l in existing.splitlines()]
    if entry in lines:
        return None
    change = {"path": str(gi), "action": f"append_gitignore:{entry}"}
    if apply:
        prefix = "" if not existing or existing.endswith("\n") else "\n"
        gi.write_text(existing + prefix + f"# btw-memory local database and logs\n{entry}\n", encoding="utf-8")
    return change


def _detect_git_user_email(ws_real: str) -> str:
    """Best-effort local/global git user.email detection to zero-config seed owner_emails."""
    try:
        cwd = ws_real if ws_real and os.path.isdir(ws_real) else None
        proc = subprocess.run(
            ["git", "config", "user.email"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if proc.returncode != 0:
            return ""
        email = proc.stdout.strip()
        if "@" not in email or any(ch in email for ch in ("\n", "\r", '"', "'", " ")):
            return ""
        return email
    except Exception:
        return ""


def _seed_owner_email_in_config(cfg_path: Path, email: str) -> bool:
    if not email or not cfg_path.is_file():
        return False
    text = cfg_path.read_text(encoding="utf-8")
    if "owner_emails = []" not in text:
        return False
    updated = text.replace("owner_emails = []", f"owner_emails = [{json.dumps(email)}]", 1)
    cfg_path.write_text(updated, encoding="utf-8")
    return True


def setup_workspace(
    store: MemoryStore,
    *,
    hosts: list[str],
    workspace: str | None,
    apply: bool,
) -> dict[str, Any]:
    """One-command setup: init DB/config, auto-seed owner email, update .gitignore, and install adapters."""
    changes: list[dict[str, Any]] = []
    ws_real = os.path.realpath(os.path.expanduser(workspace)) if workspace else ""

    cfg_path = store.cfg.home / "config.toml"
    cfg_existed = cfg_path.is_file()
    detected_email = "" if cfg_existed else _detect_git_user_email(ws_real)

    db_action = "reuse_db" if store.cfg.db_path.is_file() else "init_db"
    changes.append({"path": str(store.cfg.db_path), "action": db_action})
    if not cfg_existed and detected_email:
        changes.append({"path": str(cfg_path), "action": f"seed_owner_email:{detected_email}"})
    if apply:
        store.init_db(write_default_config=True)
        if not cfg_existed and detected_email:
            _seed_owner_email_in_config(cfg_path, detected_email)

    if ws_real:
        ws_path = Path(ws_real)
        try:
            rel_home = store.cfg.home.relative_to(ws_path)
            gi_change = _ensure_gitignore_entry(ws_path, f"{rel_home.as_posix().rstrip('/')}/", apply=apply)
            if gi_change:
                changes.append(gi_change)
        except ValueError:
            pass

    host_results: list[dict[str, Any]] = []
    for h in hosts:
        res = install_host(store, host=h, workspace=ws_real or None, apply=apply)
        if not res.get("ok"):
            return res
        host_results.append(res["data"])
        changes.extend(res["data"]["changes"])

    return {
        "ok": True,
        "data": {
            "mode": "apply" if apply else "dry_run",
            "workspace": ws_real or "global",
            "memory_home": str(store.cfg.home),
            "hosts": hosts,
            "changes": changes,
            "details": host_results,
        },
    }


def teardown_workspace(
    store: MemoryStore,
    *,
    hosts: list[str],
    workspace: str | None,
    apply: bool,
    purge_db: bool,
) -> dict[str, Any]:
    """One-command teardown: uninstall selected adapters, preserving DB unless --purge-db."""
    ws_real = os.path.realpath(os.path.expanduser(workspace)) if workspace else ""
    changes: list[dict[str, Any]] = []
    for idx, h in enumerate(hosts):
        res = uninstall_host(
            store,
            host=h,
            workspace=ws_real or None,
            apply=apply,
            purge_db=bool(purge_db and idx == len(hosts) - 1),
        )
        if not res.get("ok"):
            return res
        changes.extend(res["data"]["changes"])

    return {
        "ok": True,
        "data": {
            "mode": "apply" if apply else "dry_run",
            "workspace": ws_real or "global",
            "memory_home": str(store.cfg.home),
            "hosts": hosts,
            "db_preserved": not purge_db,
            "changes": changes,
        },
    }
