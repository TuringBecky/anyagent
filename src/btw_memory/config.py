"""Configuration loader and defaults for btw-memory."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import tomllib
from typing import Any


@dataclass(frozen=True)
class ReviewExplicitConfig:
    api_format: str = "openai-responses"  # "openai-responses" | "openai-chat"
    base_url: str = ""
    model: str = ""
    api_key_env: str = "BTW_MEMORY_REVIEW_API_KEY"
    api_key_file: str = ""
    timeout_sec: int = 45
    reasoning_effort: str = ""


@dataclass(frozen=True)
class ReviewConfig:
    enabled: bool = True
    interval_user_turns: int = 10
    route: str = "host_same_model"  # "host_same_model" | "explicit_http" | "disabled"
    max_input_tokens: int = 12000
    max_output_tokens: int = 800
    lease_seconds: int = 120
    auto_consolidate_interval_hours: int = 0  # 0 = off; >0 = lazy background consolidation every N hours
    explicit_http: ReviewExplicitConfig = field(default_factory=ReviewExplicitConfig)


@dataclass(frozen=True)
class BudgetConfig:
    user_chars: int = 1375
    project_chars: int = 2200
    context_chars: int = 2000
    chat_chars: int = 1500


@dataclass(frozen=True)
class ArchiveConfig:
    allow_tool_excerpts: bool = False
    excluded_projects: tuple[str, ...] = ()
    registered_workspaces: tuple[str, ...] = ()


PRIVACY_PRESETS: dict[str, tuple[str, ...]] = {
    "none": (),
    "workplace": (
        "salary",
        "compensation",
        "performance review",
        "薪酬",
        "薪资",
        "绩效",
        "晋升",
        "报销",
        "离职补偿",
    ),
}


@dataclass(frozen=True)
class PrivacyConfig:
    preset: str = "none"  # "none" | "workplace"
    deny_keywords: tuple[str, ...] = ()
    deny_patterns: tuple[str, ...] = ()


@dataclass(frozen=True)
class ContextsConfig:
    # Map channel/chat_id -> logical context_id ("1 logical context x N channels x N people")
    channels: dict[str, str] = field(default_factory=dict)
    # "auto" | "true" | "false":
    #   auto  = allow single-group/local, automatically isolate group writes when >=2 group chats or any context binding exists
    #   true  = always block group writes to workspace-wide `project`
    #   false = always allow group writes to `project`
    isolate_group_project_writes: str = "auto"


@dataclass(frozen=True)
class SearchConfig:
    limit: int = 5
    max_window: int = 5
    max_snippet_chars: int = 400


@dataclass(frozen=True)
class IdentityConfig:
    local_actor_id: str = "owner"
    owner_open_ids: tuple[str, ...] = ()
    owner_emails: tuple[str, ...] = ()
    group_inject_user_memory: bool = False


@dataclass(frozen=True)
class Config:
    home: Path
    db_path: Path
    logs_dir: Path
    pending_dir: Path
    review: ReviewConfig = field(default_factory=ReviewConfig)
    budgets: BudgetConfig = field(default_factory=BudgetConfig)
    archive: ArchiveConfig = field(default_factory=ArchiveConfig)
    privacy: PrivacyConfig = field(default_factory=PrivacyConfig)
    contexts: ContextsConfig = field(default_factory=ContextsConfig)
    search: SearchConfig = field(default_factory=SearchConfig)
    identity: IdentityConfig = field(default_factory=IdentityConfig)


DEFAULT_CONFIG_TOML = """# btw-memory configuration ($BTW_MEMORY_HOME/config.toml or <workspace>/.btw-memory/config.toml)

[review]
enabled = true
interval_user_turns = 10
route = "host_same_model" # host_same_model | explicit_http | disabled
max_input_tokens = 12000
max_output_tokens = 800
auto_consolidate_interval_hours = 0 # set e.g. 24 for lazy daily consolidation without cron

[review.explicit_http]
api_format = "openai-responses"
base_url = ""
model = ""
api_key_env = "BTW_MEMORY_REVIEW_API_KEY"
api_key_file = ""
timeout_sec = 45

[budgets]
user_chars = 1375
project_chars = 2200
context_chars = 2000
chat_chars = 1500

[archive]
allow_tool_excerpts = false
excluded_projects = []
registered_workspaces = []

[privacy]
# Optional preset: "none" (default) | "workplace" (common HR/compensation/performance keywords)
preset = "none"
# Case-insensitive keywords and regexes blocked from both memory writes and history archiving
# You can also add/remove rules conversationally via memory_policy without editing this file.
deny_keywords = []
deny_patterns = []

[contexts]
# "auto" (default): automatically isolates group `project` writes once >=2 groups or any context binding exists
# "true" / "false" to override explicitly
isolate_group_project_writes = "auto"

[contexts.channels]
# Static channel -> context mappings (optional; you can also bind conversationally in chat via memory_policy)
# "oc_channel_1" = "proj_alpha"

[search]
limit = 5
max_window = 5
max_snippet_chars = 400

[identity]
local_actor_id = "owner"
owner_open_ids = []
owner_emails = []
group_inject_user_memory = false
"""


def _discover_workspace_memory_home(start: str | Path | None) -> Path | None:
    if not start:
        return None
    try:
        p = Path(os.path.realpath(os.path.expanduser(str(start))))
    except OSError:
        return None
    if not p.exists():
        return None
    cur = p if p.is_dir() else p.parent
    while True:
        for dirname in (".btw-memory", ".agent-memory"):
            cand = cur / dirname
            if cand.is_dir():
                return Path(os.path.realpath(cand))
        if (cur / ".git").exists():
            break
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return None


def resolve_home(override: str | Path | None = None, *, workspace: str | Path | None = None) -> Path:
    if override is not None and str(override).strip():
        return Path(os.path.realpath(os.path.expanduser(str(override))))
    env_home = (os.environ.get("BTW_MEMORY_HOME") or os.environ.get("AGENT_MEMORY_HOME") or "").strip()
    if env_home:
        return Path(os.path.realpath(os.path.expanduser(env_home)))
    for probe in (workspace, os.getcwd()):
        found = _discover_workspace_memory_home(probe)
        if found is not None:
            return found
    return Path(os.path.realpath(os.path.expanduser("~/.btw-memory")))


def ensure_home_dirs(home: Path) -> None:
    home.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(home, 0o700)
    except OSError:
        pass
    for sub in ("logs", "pending_events"):
        p = home / sub
        p.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(p, 0o700)
        except OSError:
            pass


def _str_tuple(val: Any) -> tuple[str, ...]:
    if not isinstance(val, list):
        return ()
    return tuple(str(x).strip() for x in val if str(x).strip())


def load_config(home_override: str | Path | None = None, *, workspace: str | Path | None = None) -> Config:
    home = resolve_home(home_override, workspace=workspace)
    cfg_file = home / "config.toml"
    raw: dict[str, Any] = {}
    if cfg_file.is_file():
        with cfg_file.open("rb") as f:
            raw = tomllib.load(f)

    rev_raw = raw.get("review", {}) if isinstance(raw.get("review"), dict) else {}
    exp_raw = rev_raw.get("explicit_http", {}) if isinstance(rev_raw.get("explicit_http"), dict) else {}
    explicit = ReviewExplicitConfig(
        api_format=str(exp_raw.get("api_format", "openai-responses")),
        base_url=str(exp_raw.get("base_url", "")).strip(),
        model=str(exp_raw.get("model", "")).strip(),
        api_key_env=str(exp_raw.get("api_key_env", "BTW_MEMORY_REVIEW_API_KEY")).strip(),
        api_key_file=str(exp_raw.get("api_key_file", "")).strip(),
        timeout_sec=int(exp_raw.get("timeout_sec", 45)),
        reasoning_effort=str(exp_raw.get("reasoning_effort", "")).strip(),
    )
    review = ReviewConfig(
        enabled=bool(rev_raw.get("enabled", True)),
        interval_user_turns=max(1, int(rev_raw.get("interval_user_turns", 10))),
        route=str(rev_raw.get("route", "host_same_model")).strip(),
        max_input_tokens=max(500, int(rev_raw.get("max_input_tokens", 12000))),
        max_output_tokens=max(100, int(rev_raw.get("max_output_tokens", 800))),
        lease_seconds=max(15, int(rev_raw.get("lease_seconds", 120))),
        auto_consolidate_interval_hours=max(0, int(rev_raw.get("auto_consolidate_interval_hours", 0))),
        explicit_http=explicit,
    )

    bud_raw = raw.get("budgets", {}) if isinstance(raw.get("budgets"), dict) else {}
    budgets = BudgetConfig(
        user_chars=max(200, int(bud_raw.get("user_chars", 1375))),
        project_chars=max(200, int(bud_raw.get("project_chars", 2200))),
        context_chars=max(200, int(bud_raw.get("context_chars", 2000))),
        chat_chars=max(200, int(bud_raw.get("chat_chars", 1500))),
    )

    arc_raw = raw.get("archive", {}) if isinstance(raw.get("archive"), dict) else {}
    archive = ArchiveConfig(
        allow_tool_excerpts=bool(arc_raw.get("allow_tool_excerpts", False)),
        excluded_projects=tuple(os.path.realpath(os.path.expanduser(p)) for p in _str_tuple(arc_raw.get("excluded_projects"))),
        registered_workspaces=tuple(os.path.realpath(os.path.expanduser(p)) for p in _str_tuple(arc_raw.get("registered_workspaces"))),
    )

    priv_raw = raw.get("privacy", {}) if isinstance(raw.get("privacy"), dict) else {}
    preset_name = str(priv_raw.get("preset", "none")).strip().lower()
    if preset_name not in PRIVACY_PRESETS:
        preset_name = "none"
    merged_kw = tuple(dict.fromkeys((*PRIVACY_PRESETS[preset_name], *_str_tuple(priv_raw.get("deny_keywords")))))
    privacy = PrivacyConfig(
        preset=preset_name,
        deny_keywords=merged_kw,
        deny_patterns=_str_tuple(priv_raw.get("deny_patterns")),
    )

    ctx_raw = raw.get("contexts", {}) if isinstance(raw.get("contexts"), dict) else {}
    ch_raw = ctx_raw.get("channels", {}) if isinstance(ctx_raw.get("channels"), dict) else {}
    channels = {
        str(k).strip(): str(v).strip()
        for k, v in ch_raw.items()
        if str(k).strip() and str(v).strip()
    }
    raw_iso = ctx_raw.get("isolate_group_project_writes", "auto")
    if isinstance(raw_iso, bool):
        iso_mode = "true" if raw_iso else "false"
    else:
        s_iso = str(raw_iso).strip().lower()
        iso_mode = s_iso if s_iso in ("auto", "true", "false") else "auto"
    contexts = ContextsConfig(
        channels=channels,
        isolate_group_project_writes=iso_mode,
    )

    sea_raw = raw.get("search", {}) if isinstance(raw.get("search"), dict) else {}
    search = SearchConfig(
        limit=max(1, min(20, int(sea_raw.get("limit", 5)))),
        max_window=max(1, min(10, int(sea_raw.get("max_window", 5)))),
        max_snippet_chars=max(80, min(2000, int(sea_raw.get("max_snippet_chars", 400)))),
    )

    id_raw = raw.get("identity", {}) if isinstance(raw.get("identity"), dict) else {}
    identity = IdentityConfig(
        local_actor_id=str(id_raw.get("local_actor_id", "owner")).strip() or "owner",
        owner_open_ids=_str_tuple(id_raw.get("owner_open_ids")),
        owner_emails=tuple(e.lower() for e in _str_tuple(id_raw.get("owner_emails"))),
        group_inject_user_memory=bool(id_raw.get("group_inject_user_memory", False)),
    )

    return Config(
        home=home,
        db_path=home / "state.db",
        logs_dir=home / "logs",
        pending_dir=home / "pending_events",
        review=review,
        budgets=budgets,
        archive=archive,
        privacy=privacy,
        contexts=contexts,
        search=search,
        identity=identity,
    )


def resolve_review_api_key(cfg: ReviewExplicitConfig) -> str | None:
    if cfg.api_key_env:
        val = os.environ.get(cfg.api_key_env, "").strip()
        if val:
            return val
    if cfg.api_key_file:
        p = Path(os.path.expanduser(cfg.api_key_file))
        if p.is_file():
            try:
                val = p.read_text(encoding="utf-8").strip()
                if val:
                    return val
            except OSError:
                return None
    return None
