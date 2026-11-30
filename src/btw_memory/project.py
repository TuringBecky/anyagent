"""Canonical project root and identity resolution."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable

from .config import Config


class ProjectResolutionError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _find_git_root(path: Path) -> Path | None:
    cur = path if path.is_dir() else path.parent
    while True:
        if (cur / ".git").exists():
            return Path(os.path.realpath(cur))
        parent = cur.parent
        if parent == cur:
            return None
        cur = parent


def _find_registered_root(path: Path, registered: tuple[str, ...]) -> Path | None:
    rp = os.path.realpath(path)
    best: str | None = None
    for reg in registered:
        if rp == reg or rp.startswith(reg.rstrip(os.sep) + os.sep):
            if best is None or len(reg) > len(best):
                best = reg
    return Path(best) if best else None


def resolve_project_root(workspace: str | Path, cfg: Config) -> str:
    """Resolve canonical project root via realpath + git root or registered workspace."""
    if not workspace or not str(workspace).strip():
        raise ProjectResolutionError("NO_PROJECT", "workspace path is empty")
    raw_path = Path(os.path.realpath(os.path.expanduser(str(workspace))))
    if not raw_path.exists():
        raise ProjectResolutionError("NO_PROJECT", f"workspace path does not exist: {workspace}")

    root = _find_git_root(raw_path)
    if root is None:
        root = _find_registered_root(raw_path, cfg.archive.registered_workspaces)
    if root is None:
        raise ProjectResolutionError(
            "UNREGISTERED_WORKSPACE",
            f"non-git workspace must be registered in config.toml archive.registered_workspaces: {raw_path}",
        )

    canonical = os.path.realpath(root)
    if is_project_excluded(canonical, cfg):
        raise ProjectResolutionError("EXCLUDED_PROJECT", f"project is excluded from memory capture: {canonical}")
    return canonical


def resolve_unique_project(workspace_paths: Iterable[str | Path], cfg: Config) -> str:
    """Resolve a single unambiguous project root across one or more workspace roots."""
    roots: set[str] = set()
    last_err: ProjectResolutionError | None = None
    paths = [p for p in workspace_paths if p and str(p).strip()]
    if not paths:
        raise ProjectResolutionError("NO_PROJECT", "no workspace paths provided")
    for p in paths:
        try:
            roots.add(resolve_project_root(p, cfg))
        except ProjectResolutionError as exc:
            last_err = exc
    if len(roots) == 1:
        return next(iter(roots))
    if len(roots) > 1:
        raise ProjectResolutionError(
            "AMBIGUOUS_WORKSPACE",
            f"multiple distinct projects active ({len(roots)}); refusing ambiguous project-scoped access",
        )
    if last_err is not None:
        raise last_err
    raise ProjectResolutionError("NO_PROJECT", "could not resolve project root")


def is_project_excluded(canonical_project: str, cfg: Config) -> bool:
    for ex in cfg.archive.excluded_projects:
        if canonical_project == ex or canonical_project.startswith(ex.rstrip(os.sep) + os.sep):
            return True
    return False


def normalize_actor_id(
    cfg: Config,
    *,
    host_chat_type: str = "local",
    open_id: str = "",
    email: str = "",
    raw_actor: str = "",
) -> str:
    """Map authentic sender info to a stable actor_id, unifying owner across local & Feishu."""
    if open_id and open_id in cfg.identity.owner_open_ids:
        return cfg.identity.local_actor_id
    if email and email.lower() in cfg.identity.owner_emails:
        return cfg.identity.local_actor_id
    if open_id:
        return f"feishu:{open_id}"
    if raw_actor:
        return raw_actor
    if host_chat_type == "local":
        return cfg.identity.local_actor_id
    return ""


def make_user_scope(actor_id: str) -> str:
    if not actor_id:
        raise ValueError("actor_id is required for user scope")
    return f"user:{actor_id}"


def make_project_scope(project: str) -> str:
    if not project:
        raise ValueError("project is required for project scope")
    return f"project:{project}"


def make_chat_scope(project: str, chat_id: str) -> str:
    if not project or not chat_id:
        raise ValueError("project and chat_id are required for chat scope")
    return f"chat:{project}:{chat_id}"


def make_context_scope(project: str, context_id: str) -> str:
    if not project or not context_id:
        raise ValueError("project and context_id are required for context scope")
    return f"ctx:{project}:{context_id}"


def resolve_context_id(cfg: Config, *, chat_id: str = "", explicit_context_id: str = "") -> str:
    """Resolve logical shared context_id from explicit tag or [contexts.channels] mapping."""
    if explicit_context_id and explicit_context_id.strip():
        return explicit_context_id.strip()
    if chat_id and chat_id in cfg.contexts.channels:
        return cfg.contexts.channels[chat_id]
    return ""
