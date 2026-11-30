"""Botmux message parsing, credential filtering, and evidence verification."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import re
import sqlite3
from typing import Any

from .config import Config
from .project import normalize_actor_id


KEY_PATTERN = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z0-9_]+)*$")

SECRET_PATTERNS = [
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"\b(?:sk|rk|pk)-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z\-_]{25,}\b"),
    re.compile(r"(?i)\b(?:bearer|authorization)\s*[:=]\s*[A-Za-z0-9._\-]{20,}"),
    re.compile(r"(?i)\b(?:api[_-]?key|app[_-]?secret|access[_-]?token|password|passwd|secret[_-]?key)\s*[:=]\s*['\"]?[A-Za-z0-9._\-+/=]{12,}"),
]

_USER_MSG_RE = re.compile(r"<user_message>(.*?)</user_message>", re.DOTALL)
_SENDER_RE = re.compile(r"<sender\b([^>]*)/>", re.DOTALL)
_ATTR_RE = re.compile(r'([a-zA-Z0-9_:-]+)\s*=\s*"([^"]*)"')
_CHAT_ID_RE = re.compile(r"<chatId>\s*([^<\s]+)\s*</chatId>", re.DOTALL)
_BOTMUX_NOISE_RE = re.compile(
    r"<(?:botmux_formatting|botmux_reminder|botmux_routing|mentions|message_location)\b[^>]*>.*?</(?:botmux_formatting|botmux_reminder|botmux_routing|mentions|message_location)>|"
    r"<(?:sender|message_location|mention)\b[^>]*/>|"
    r"</?file\b[^>]*>",
    re.DOTALL,
)


@dataclass(frozen=True)
class ParsedMessage:
    clean_text: str
    sender_type: str  # "user" | "assistant" | "app"
    sender_open_id: str
    sender_name: str
    sender_email: str
    actor_id: str
    chat_id: str
    chat_type_hint: str  # "" | "group" | "p2p"


def parse_botmux_message(
    raw_text: str,
    role: str,
    cfg: Config,
    *,
    default_chat_type: str = "local",
    default_actor_id: str = "",
    explicit_sender_id: str = "",
    explicit_sender_name: str = "",
    explicit_sender_type: str = "",
    explicit_chat_id: str = "",
) -> ParsedMessage:
    """Strip Botmux XML envelopes and extract authentic sender/chat metadata."""
    text = raw_text or ""
    if role == "assistant":
        return ParsedMessage(
            clean_text=text.strip(),
            sender_type="assistant",
            sender_open_id="",
            sender_name="",
            sender_email="",
            actor_id="assistant",
            chat_id=explicit_chat_id,
            chat_type_hint="",
        )

    sender_open_id = ""
    sender_name = explicit_sender_name
    sender_email = ""
    sender_type = explicit_sender_type or "user"
    chat_id = explicit_chat_id
    chat_type_hint = ""

    m_sender = _SENDER_RE.search(text)
    if m_sender:
        attrs = dict(_ATTR_RE.findall(m_sender.group(1)))
        sender_type = attrs.get("type", sender_type) or "user"
        sender_open_id = attrs.get("open_id", "")
        sender_name = attrs.get("name", sender_name)
        sender_email = attrs.get("email", "")

    m_chat = _CHAT_ID_RE.search(text)
    if m_chat and not chat_id:
        chat_id = m_chat.group(1).strip()

    if (
        "<mentions>" in text
        or "群聊会话中" in text
        or 'placement="chat"' in text
        or (chat_id.startswith("oc_") and default_chat_type == "group")
    ):
        chat_type_hint = "group"

    m_user = _USER_MSG_RE.search(text)
    if m_user:
        clean = m_user.group(1).strip()
    else:
        clean = _BOTMUX_NOISE_RE.sub("", text).strip()

    # Strip simple HTML <p> wrappers occasionally present in Feishu post envelopes
    if clean.startswith("<p>") and clean.endswith("</p>"):
        clean = re.sub(r"</?p>", "\n", clean).strip()
        clean = re.sub(r"\n{3,}", "\n\n", clean)

    if sender_type == "app":
        actor_id = f"app:{sender_open_id or sender_name or 'bot'}"
    else:
        actor_id = normalize_actor_id(
            cfg,
            host_chat_type=default_chat_type,
            open_id=sender_open_id,
            email=sender_email,
            raw_actor=explicit_sender_id or default_actor_id,
        )

    return ParsedMessage(
        clean_text=clean,
        sender_type=sender_type,
        sender_open_id=sender_open_id,
        sender_name=sender_name,
        sender_email=sender_email,
        actor_id=actor_id,
        chat_id=chat_id,
        chat_type_hint=chat_type_hint,
    )


def contains_secret(text: str) -> bool:
    if not text:
        return False
    for pat in SECRET_PATTERNS:
        if pat.search(text):
            return True
    return False


def matches_privacy_deny(
    text: str,
    cfg: Config | None,
    *,
    extra_keywords: tuple[str, ...] = (),
    extra_patterns: tuple[str, ...] = (),
) -> bool:
    """Check static [privacy] and dynamic DB deny_keywords/deny_patterns (case-insensitive)."""
    if not text:
        return False
    low = text.lower()
    all_kw = (*(cfg.privacy.deny_keywords if cfg is not None else ()), *extra_keywords)
    for kw in all_kw:
        if kw and kw.lower() in low:
            return True
    all_pat = (*(cfg.privacy.deny_patterns if cfg is not None else ()), *extra_patterns)
    for pat_str in all_pat:
        if not pat_str:
            continue
        try:
            if re.search(pat_str, text, re.IGNORECASE):
                return True
        except re.error:
            continue
    return False


def check_content_policy(
    text: str,
    cfg: Config | None = None,
    *,
    extra_keywords: tuple[str, ...] = (),
    extra_patterns: tuple[str, ...] = (),
) -> tuple[bool, str]:
    """Return (allowed, reject_code)."""
    if contains_secret(text):
        return False, "SECRET_REJECTED"
    if matches_privacy_deny(text, cfg, extra_keywords=extra_keywords, extra_patterns=extra_patterns):
        return False, "POLICY_REJECTED"
    return True, ""


def validate_memory_key(key: str) -> bool:
    return bool(key and len(key) <= 96 and KEY_PATTERN.match(key))


def normalize_ws(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def synthetic_entry_id(position: int, role: str, text: str) -> str:
    """Versioned fallback ID when host provides no stable native entry ID (never hash body alone)."""
    digest = hashlib.sha256(f"{role}\0{text}".encode("utf-8")).hexdigest()[:12]
    return f"v1:{position}:{digest}"


def verify_evidence_in_session(
    con: sqlite3.Connection,
    *,
    sid: str,
    scope: str,
    evidence: dict[str, Any] | None,
    max_msg_id: int | None = None,
    required_actor_id: str | None = None,
) -> sqlite3.Row | None:
    """Verify that evidence resolves to an archived message in the current trusted session."""
    if not isinstance(evidence, dict):
        return None

    entry = str(evidence.get("entry") or evidence.get("source_entry") or "").strip()
    quote = str(evidence.get("quote") or "").strip()
    if not entry and not quote:
        return None

    allowed_roles = ("user",) if scope == "user" else ("user", "tool_excerpt", "external")
    role_placeholders = ",".join("?" for _ in allowed_roles)

    params: list[Any] = [sid, *allowed_roles]
    where = [f"sid = ? AND role IN ({role_placeholders})"]
    if max_msg_id is not None:
        where.append("id <= ?")
        params.append(max_msg_id)
    if scope == "user":
        where.append("sender_type = 'user'")
        if required_actor_id:
            where.append("sender_id = ?")
            params.append(required_actor_id)
    else:
        # In multi-user/bot groups, shared rules must come from human users, verified tool_excerpts, or external feeds
        where.append("(role IN ('tool_excerpt', 'external') OR sender_type = 'user')")

    if entry:
        row = con.execute(
            f"SELECT * FROM messages WHERE {' AND '.join(where)} AND entry = ?",
            [*params, entry],
        ).fetchone()
        if row is None:
            return None
        if quote and not _quote_matches(row["body"], quote):
            return None
        return row

    rows = con.execute(
        f"SELECT * FROM messages WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT 40",
        params,
    ).fetchall()
    for row in rows:
        if _quote_matches(row["body"], quote):
            return row
    return None


def _quote_matches(body: str, quote: str) -> bool:
    if not quote or not body:
        return False
    if quote in body:
        return True
    nb = normalize_ws(body).lower()
    nq = normalize_ws(quote).lower()
    return bool(nq and len(nq) >= 2 and nq in nb)
