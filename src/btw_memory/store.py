"""SQLite persistence, schema migration, FTS5 trigram search, and observability."""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
from importlib import resources
import json
import os
from pathlib import Path
import shutil
import sqlite3
import time
from typing import Any, Iterator

from .config import Config, DEFAULT_CONFIG_TOML, ensure_home_dirs


SCHEMA_VERSION = 3

MIGRATIONS: tuple[tuple[int, str], ...] = (
    (1, "001_init.sql"),
    (2, "002_v2_contexts_history_sources.sql"),
    (3, "003_v3_dynamic_policies.sql"),
)


def now_ms() -> int:
    return int(time.time() * 1000)


def _read_migration_sql(filename: str) -> str:
    try:
        ref = resources.files("btw_memory").joinpath("migrations", filename)
        if ref.is_file():
            return ref.read_text(encoding="utf-8")
    except Exception:
        pass
    pkg_dir = Path(__file__).resolve().parent
    for candidate in (pkg_dir / "migrations" / filename, pkg_dir.parent.parent / "migrations" / filename):
        if candidate.is_file():
            return candidate.read_text(encoding="utf-8")
    raise FileNotFoundError(f"migration file not found: {filename}")


def check_fts5_trigram() -> tuple[bool, str]:
    try:
        con = sqlite3.connect(":memory:")
        try:
            con.execute("CREATE VIRTUAL TABLE _probe USING fts5(body, tokenize='trigram')")
            con.execute("INSERT INTO _probe VALUES (?)", ("测试 trigram pnpm",))
            rows = con.execute("SELECT * FROM _probe WHERE _probe MATCH ?", ('"pnpm"',)).fetchall()
            return (len(rows) == 1, f"sqlite {sqlite3.sqlite_version} fts5+trigram ok")
        finally:
            con.close()
    except sqlite3.Error as exc:
        return (False, f"sqlite {sqlite3.sqlite_version} fts5+trigram unavailable: {exc}")


class MemoryStore:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg

    def init_db(self, *, write_default_config: bool = True) -> dict[str, Any]:
        ensure_home_dirs(self.cfg.home)
        cfg_path = self.cfg.home / "config.toml"
        if write_default_config and not cfg_path.exists():
            cfg_path.write_text(DEFAULT_CONFIG_TOML, encoding="utf-8")
            try:
                os.chmod(cfg_path, 0o600)
            except OSError:
                pass

        fts_ok, fts_msg = check_fts5_trigram()
        if not fts_ok:
            raise RuntimeError(fts_msg)

        existed = self.cfg.db_path.exists()
        with self.connect() as con:
            cur_ver = int(con.execute("PRAGMA user_version").fetchone()[0])
            if cur_ver < SCHEMA_VERSION:
                if existed and cur_ver > 0:
                    bak = self.cfg.home / f"state.db.bak.v{cur_ver}.{now_ms()}"
                    shutil.copy2(self.cfg.db_path, bak)
                    try:
                        os.chmod(bak, 0o600)
                    except OSError:
                        pass
                for ver, fname in MIGRATIONS:
                    if cur_ver < ver:
                        con.executescript(_read_migration_sql(fname))
                        cur_ver = ver
            con.execute("PRAGMA journal_mode = WAL")

        try:
            os.chmod(self.cfg.db_path, 0o600)
        except OSError:
            pass

        return {
            "home": str(self.cfg.home),
            "db_path": str(self.cfg.db_path),
            "schema_version": SCHEMA_VERSION,
            "fts5": fts_msg,
        }

    def connect(self) -> sqlite3.Connection:
        ensure_home_dirs(self.cfg.home)
        con = sqlite3.connect(str(self.cfg.db_path), timeout=3.0, isolation_level=None)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys = ON")
        con.execute("PRAGMA busy_timeout = 3000")
        return con

    @contextmanager
    def write_tx(self) -> Iterator[sqlite3.Connection]:
        con = self.connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            yield con
            con.execute("COMMIT")
        except Exception:
            try:
                if con.in_transaction:
                    con.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            con.close()

    @contextmanager
    def read_conn(self) -> Iterator[sqlite3.Connection]:
        con = self.connect()
        try:
            yield con
        finally:
            con.close()

    def ensure_initialized(self) -> None:
        if not self.cfg.db_path.exists():
            self.init_db(write_default_config=False)
            return
        with self.read_conn() as con:
            ver = con.execute("PRAGMA user_version").fetchone()[0]
        if ver < SCHEMA_VERSION:
            self.init_db(write_default_config=False)

    def make_sid(self, host: str, native_id: str, project: str) -> str:
        raw = f"{host}\0{native_id}\0{project}".encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:24]

    def get_or_create_session(
        self,
        con: sqlite3.Connection,
        *,
        host: str,
        native_id: str,
        project: str,
        chat_type: str = "local",
        chat_id: str = "",
        context_id: str = "",
        actor_id: str = "owner",
        visibility: str | None = None,
    ) -> sqlite3.Row:
        sid = self.make_sid(host, native_id, project)
        row = con.execute("SELECT * FROM sessions WHERE id = ?", (sid,)).fetchone()
        if row is not None:
            if context_id and not row["context_id"]:
                con.execute(
                    "UPDATE sessions SET context_id = ?, updated_ms = ? WHERE id = ?",
                    (context_id, now_ms(), sid),
                )
                row = con.execute("SELECT * FROM sessions WHERE id = ?", (sid,)).fetchone()
            return row
        if visibility:
            vis = visibility
        elif context_id and chat_type == "group":
            vis = "context"
        elif chat_type == "group":
            vis = "group"
        else:
            vis = "private_actor"
        ts = now_ms()
        con.execute(
            """
            INSERT INTO sessions(
              id, host, native_id, project, chat_type, chat_id, context_id, actor_id, visibility, cursor, purged, created_ms, updated_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0, ?, ?)
            """,
            (sid, host, native_id, project, chat_type, chat_id, context_id, actor_id, vis, ts, ts),
        )
        return con.execute("SELECT * FROM sessions WHERE id = ?", (sid,)).fetchone()

    def record_memory_history(
        self,
        con: sqlite3.Connection,
        *,
        scope_id: str,
        key: str,
        rev: int,
        value: str | None,
        status: str,
        source_id: int | None,
        source_host: str | None,
        source_session: str | None,
        source_entry: str | None,
        source_url: str | None,
        updated_ms: int,
    ) -> None:
        """Record revision lineage and mark any earlier active revisions as superseded."""
        if status in ("active", "forgotten"):
            con.execute(
                "UPDATE memory_history SET status = 'superseded' WHERE scope_id = ? AND key = ? AND status = 'active' AND rev < ?",
                (scope_id, key, rev),
            )
        con.execute(
            """
            INSERT OR REPLACE INTO memory_history(
              scope_id, key, rev, value, status, source_id, source_host, source_session, source_entry, source_url, updated_ms
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                scope_id,
                key,
                rev,
                value,
                status,
                source_id,
                source_host,
                source_session,
                source_entry,
                source_url or "",
                updated_ms,
            ),
        )

    def rebuild_fts(self) -> dict[str, Any]:
        with self.write_tx() as con:
            con.execute("INSERT INTO history_fts(history_fts) VALUES('rebuild')")
            count = con.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        return {"rebuilt": True, "messages": count}

    def purge_session(self, *, host: str, native_id: str, project: str) -> dict[str, Any]:
        """Explicitly delete a session's messages, invalidate sole-source memories, cancel jobs, and block re-import."""
        sid = self.make_sid(host, native_id, project)
        ts = now_ms()
        with self.write_tx() as con:
            sess = con.execute("SELECT * FROM sessions WHERE id = ?", (sid,)).fetchone()
            if sess is None:
                return {"ok": True, "found": False, "sid": sid}

            # Invalidate memories whose source_id belongs to this session (keep tombstone rev+1)
            msg_ids = [r[0] for r in con.execute("SELECT id FROM messages WHERE sid = ?", (sid,)).fetchall()]
            invalidated = 0
            if msg_ids:
                placeholders = ",".join("?" for _ in msg_ids)
                mem_rows = con.execute(
                    f"SELECT scope_id, key, rev FROM memories WHERE source_id IN ({placeholders}) AND value IS NOT NULL",
                    msg_ids,
                ).fetchall()
                for m in mem_rows:
                    new_rev = int(m["rev"]) + 1
                    con.execute(
                        """
                        UPDATE memories
                        SET value = NULL, rev = ?, source_id = NULL, source_url = NULL, updated_ms = ?
                        WHERE scope_id = ? AND key = ?
                        """,
                        (new_rev, ts, m["scope_id"], m["key"]),
                    )
                    self.record_memory_history(
                        con,
                        scope_id=m["scope_id"],
                        key=m["key"],
                        rev=new_rev,
                        value=None,
                        status="forgotten",
                        source_id=None,
                        source_host=host,
                        source_session=native_id,
                        source_entry="session_purged",
                        source_url="",
                        updated_ms=ts,
                    )
                    invalidated += 1

            deleted_msgs = con.execute("DELETE FROM messages WHERE sid = ?", (sid,)).rowcount
            con.execute("DELETE FROM turns WHERE sid = ?", (sid,))
            cancelled_jobs = con.execute(
                """
                UPDATE review_jobs
                SET state = 'cancelled', lease_until_ms = NULL, updated_ms = ?
                WHERE sid = ? AND state IN ('pending', 'leased')
                """,
                (ts, sid),
            ).rowcount
            con.execute(
                "UPDATE sessions SET purged = 1, cursor = NULL, updated_ms = ? WHERE id = ?",
                (ts, sid),
            )

        self.log_metric("session_purge", host=host, sid=sid, deleted_msgs=deleted_msgs, invalidated=invalidated)
        return {
            "ok": True,
            "found": True,
            "sid": sid,
            "deleted_messages": deleted_msgs,
            "invalidated_memories": invalidated,
            "cancelled_jobs": cancelled_jobs,
            "note": "Host-native transcript files are not automatically deleted.",
        }

    def log_metric(self, event: str, **fields: Any) -> None:
        """Append structured operational metrics (never message plaintext)."""
        try:
            ensure_home_dirs(self.cfg.home)
            log_path = self.cfg.logs_dir / "metrics.jsonl"
            rec = {"ts_ms": now_ms(), "event": event}
            for k, v in fields.items():
                if k in ("body", "quote", "value", "text", "token", "api_key", "secret"):
                    continue
                rec[k] = v
            with log_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            try:
                os.chmod(log_path, 0o600)
            except OSError:
                pass
        except OSError:
            pass
