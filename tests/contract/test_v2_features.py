"""Contract and E2E tests for v0.2 capabilities: migration v1->v2, context routing, external ingest, privacy filters, history, export, and consolidation."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
BTW_BIN = str(ROOT / "bin" / "btw-memory")

from btw_memory.config import load_config
from btw_memory.export import export_memory_view
from btw_memory.ingest import ingest_external_source, ingest_turn_settled, render_snapshot, session_open
from btw_memory.review import consolidate_recent
from btw_memory.store import MemoryStore, _read_migration_sql
from btw_memory.tools import ToolContext, execute_memory_tool, execute_session_search


def _mk_git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(path), "init", "-q"], check=True)
    return Path(os.path.realpath(path))


class TestV2Features(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.home = self.base / "btw_v2_home"
        self.repo = _mk_git_repo(self.base / "bot_ws")
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "config.toml").write_text(
            '[privacy]\n'
            'deny_keywords = ["薪酬", "绩效"]\n'
            'deny_patterns = ["CONFIDENTIAL-[0-9]+"]\n\n'
            '[contexts]\n'
            'isolate_group_project_writes = true\n\n'
            '[contexts.channels]\n'
            '"oc_a1" = "ctx_alpha"\n'
            '"oc_a2" = "ctx_alpha"\n'
            '"oc_b1" = "ctx_beta"\n\n'
            '[identity]\n'
            'local_actor_id = "owner"\n'
            'owner_emails = ["alice@example.com"]\n'
            'group_inject_user_memory = false\n',
            encoding="utf-8",
        )
        self.cfg = load_config(self.home)
        self.store = MemoryStore(self.cfg)
        self.store.init_db(write_default_config=False)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_v1_to_v2_migration_preserves_data_and_backfills_history(self) -> None:
        mig_home = self.base / "mig_home"
        mig_home.mkdir()
        db_path = mig_home / "state.db"

        # Build a genuine v1 database using 001_init.sql
        con = sqlite3.connect(str(db_path))
        con.executescript(_read_migration_sql("001_init.sql"))
        con.execute(
            "INSERT INTO sessions(id, host, native_id, project, chat_type, chat_id, actor_id, visibility, purged, created_ms, updated_ms) "
            "VALUES ('s_v1', 'pi', 'native_1', ?, 'local', '', 'owner', 'private_actor', 0, 1000, 1000)",
            (str(self.repo),),
        )
        con.execute(
            "INSERT INTO messages(id, sid, entry, role, body, ts_ms) VALUES (1, 's_v1', 'u1', 'user', '统一用 pnpm', 1000)"
        )
        con.execute(
            "INSERT INTO memories(scope_id, key, value, rev, source_id, source_host, source_session, source_entry, updated_ms) "
            "VALUES (?, 'package.manager', 'pnpm', 1, 1, 'pi', 'native_1', 'u1', 1000)",
            (f"project:{self.repo}",),
        )
        con.commit()
        con.close()

        store_mig = MemoryStore(load_config(mig_home))
        store_mig.ensure_initialized()

        # Backup created + user_version upgraded to 2 + memory_history backfilled
        backups = list(mig_home.glob("state.db.bak.v1.*"))
        self.assertEqual(len(backups), 1)
        with store_mig.read_conn() as c2:
            self.assertGreaterEqual(int(c2.execute("PRAGMA user_version").fetchone()[0]), 2)
            hist = c2.execute("SELECT key, rev, value, status FROM memory_history").fetchall()
            self.assertEqual(len(hist), 1)
            self.assertEqual(hist[0]["key"], "package.manager")
            self.assertEqual(hist[0]["status"], "active")

    def test_context_routing_isolation_and_group_project_write_guard(self) -> None:
        # 1. Owner private DM stays invisible to all groups/contexts
        ingest_turn_settled(
            self.store,
            {
                "v": 1,
                "event": "turn_settled",
                "host": "pi",
                "session": "dm_1",
                "workspace": str(self.repo),
                "turn_key": "dm_u1",
                "outcome": "complete",
                "private": False,
                "chat_type": "p2p",
                "messages": [{"entry": "dm_u1", "role": "user", "text": "私人笔记 ONLY_IN_DM_999"}],
            },
        )

        # 2. Group channel oc_a1 (mapped to ctx_alpha) tries writing scope='project' -> blocked!
        ctx_a1 = ToolContext(
            host="pi",
            native_id="grp_a1",
            project=str(self.repo),
            chat_type="group",
            chat_id="oc_a1",
            live_messages=(
                {
                    "entry": "g_a1_1",
                    "role": "user",
                    "text": '<user_message>Alpha 项目提测日期定在 12-03</user_message><sender type="user" open_id="ou_bob" name="Bob" />',
                },
            ),
            current_turn_key="g_a1_1",
        )
        r_blocked = execute_memory_tool(
            self.store,
            ctx_a1,
            {
                "action": "put",
                "scope": "project",
                "key": "release.qa_date",
                "value": "2026-12-03",
                "expected_rev": 0,
                "evidence": {"quote": "提测日期定在 12-03"},
            },
        )
        self.assertFalse(r_blocked["ok"])
        self.assertEqual(r_blocked["error"]["code"], "SCOPE_RESTRICTED")

        # 3. Group channel oc_a1 writes to scope='context' -> succeeds under ctx_alpha!
        r_ctx = execute_memory_tool(
            self.store,
            ctx_a1,
            {
                "action": "put",
                "scope": "context",
                "key": "release.qa_date",
                "value": "2026-12-03",
                "expected_rev": 0,
                "evidence": {"quote": "提测日期定在 12-03"},
            },
        )
        self.assertTrue(r_ctx["ok"])

        # 4. Sibling channel oc_a2 (also mapped to ctx_alpha) sees the fact AND searches oc_a1 history!
        open_a2 = session_open(
            self.store,
            {
                "host": "pi",
                "session": "grp_a2",
                "workspace": str(self.repo),
                "chat_type": "group",
                "chat_id": "oc_a2",
                "private": False,
            },
        )
        self.assertIn("release.qa_date (rev=1): 2026-12-03", open_a2["data"]["snapshot"])

        ctx_a2 = ToolContext(host="pi", native_id="grp_a2", project=str(self.repo), chat_type="group", chat_id="oc_a2")
        hits_a2 = execute_session_search(self.store, ctx_a2, {"query": "提测日期"})["data"]["hits"]
        self.assertEqual(len(hits_a2), 1)
        self.assertEqual(hits_a2[0]["context_id"], "ctx_alpha")
        self.assertEqual(execute_session_search(self.store, ctx_a2, {"query": "ONLY_IN_DM_999"})["data"]["hits"], [])

        # 5. Unrelated channel oc_b1 (mapped to ctx_beta) sees ZERO ctx_alpha facts or history!
        open_b1 = session_open(
            self.store,
            {
                "host": "pi",
                "session": "grp_b1",
                "workspace": str(self.repo),
                "chat_type": "group",
                "chat_id": "oc_b1",
                "private": False,
            },
        )
        self.assertNotIn("release.qa_date", open_b1["data"]["snapshot"])
        ctx_b1 = ToolContext(host="pi", native_id="grp_b1", project=str(self.repo), chat_type="group", chat_id="oc_b1")
        self.assertEqual(execute_session_search(self.store, ctx_b1, {"query": "提测日期"})["data"]["hits"], [])

    def test_external_ingest_privacy_denylist_history_consolidate_and_export(self) -> None:
        # 1. Earlier baseline fact created first (rev=1), followed by newer external meeting feed
        from btw_memory.store import now_ms
        t_earlier = now_ms() - 60_000
        t_later = now_ms()
        ctx_local = ToolContext(
            host="pi",
            native_id="local_s1",
            project=str(self.repo),
            context_id="ctx_alpha",
            live_messages=({"entry": "u1", "role": "user", "text": "正常记录，先定 12-03", "ts_ms": t_earlier},),
            current_turn_key="u1",
        )
        r_create = execute_memory_tool(
            self.store,
            ctx_local,
            {
                "action": "put",
                "scope": "context",
                "key": "release.qa_date",
                "value": "2026-12-03",
                "expected_rev": 0,
                "evidence": {"quote": "先定 12-03"},
            },
        )
        self.assertTrue(r_create["ok"])

        # External meeting feed arrives LATER with clickable source_url + one denied privacy item
        ext_payload = {
            "workspace": str(self.repo),
            "source": "meeting",
            "source_id": "min_2026_11_30",
            "context_id": "ctx_alpha",
            "source_url": "https://example.com/minutes/2026-11-30",
            "items": [
                {
                    "entry": "m1",
                    "sender_name": "Alice",
                    "text": "评审结论：Alpha 提测日期调整为 2026-12-05，原因压测补齐。",
                    "ts_ms": t_later,
                },
                {
                    "entry": "m2",
                    "sender_name": "HR",
                    "text": "季度薪酬调整和绩效打分明细 CONFIDENTIAL-42",
                    "ts_ms": t_later,
                },
            ],
        }
        r_ext = ingest_external_source(self.store, ext_payload)
        self.assertTrue(r_ext["ok"])
        self.assertEqual(r_ext["data"]["inserted"], 1)
        self.assertEqual(r_ext["data"]["skipped"], 1)

        # Replay is idempotent and never bumps interactive turns
        r_ext2 = ingest_external_source(self.store, ext_payload)
        self.assertEqual(r_ext2["data"]["inserted"], 0)
        with self.store.read_conn() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 0)

        # Denied keyword cannot be stored via memory.put either
        r_pol = execute_memory_tool(
            self.store,
            ctx_local,
            {
                "action": "put",
                "scope": "user",
                "key": "hr.note",
                "value": "关于绩效评级的说明",
                "expected_rev": 0,
                "evidence": {"quote": "正常记录"},
            },
        )
        self.assertFalse(r_pol["ok"])
        self.assertEqual(r_pol["error"]["code"], "POLICY_REJECTED")

        # 2. Group channel oc_a2 searches external meeting and gets clickable source_url!
        ctx_a2 = ToolContext(host="pi", native_id="grp_a2", project=str(self.repo), chat_type="group", chat_id="oc_a2")
        hits = execute_session_search(self.store, ctx_a2, {"query": "压测补齐"})["data"]["hits"]
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["host"], "ext:meeting")
        self.assertEqual(hits[0]["source_url"], "https://example.com/minutes/2026-11-30")

        # 3. Consolidate newer external meeting to update rev=1 -> rev=2 with source_url

        def fake_consolidator(snap, facts, _limits):
            if snap["host"] != "ext:meeting":
                return {"ops": [], "usage": {"input_tokens": 0, "output_tokens": 0}, "route": "fake"}
            return {
                "ops": [
                    {
                        "action": "put",
                        "scope": "context",
                        "key": "release.qa_date",
                        "value": "2026-12-05（压测补齐）",
                        "expected_rev": 1,
                        "source_entry": "m1",
                        "quote": "调整为 2026-12-05",
                    },
                    {
                        # Privacy-denied value in review op must be rejected
                        "action": "put",
                        "scope": "context",
                        "key": "hr.salary",
                        "value": "薪酬调整方案",
                        "expected_rev": 0,
                        "source_entry": "m1",
                        "quote": "评审结论",
                    },
                ],
                "usage": {"input_tokens": 80, "output_tokens": 25},
                "route": "fake",
            }

        cres = consolidate_recent(
            self.store,
            project=str(self.repo),
            context_id="ctx_alpha",
            since_hours=24,
            reviewer_mode="fake",
            custom_reviewer=fake_consolidator,
        )
        self.assertTrue(cres["ok"])
        self.assertEqual(cres["data"]["writes"], 1)
        self.assertEqual(cres["data"]["conflicts"], 1)

        # 4. Inspect revision history (rev=2 active, rev=1 superseded)
        hres = execute_memory_tool(
            self.store,
            ctx_local,
            {"action": "history", "scope": "context", "key": "release.qa_date"},
        )
        self.assertTrue(hres["ok"])
        hist = hres["data"]["history"]
        self.assertEqual([(h["rev"], h["status"]) for h in hist], [(2, "active"), (1, "superseded")])
        self.assertEqual(hist[0]["source"]["url"], "https://example.com/minutes/2026-11-30")

        # 5. Export Markdown view via CLI subprocess (and verify CLI ingest-source + history)
        env = os.environ.copy()
        env["BTW_MEMORY_HOME"] = str(self.home)
        r_exp = subprocess.run(
            [BTW_BIN, "export", "--workspace", str(self.repo), "--context", "ctx_alpha", "--since-days", "7"],
            env=env,
            text=True,
            capture_output=True,
            check=True,
        )
        md = r_exp.stdout
        self.assertIn("release.qa_date` (rev=2): 2026-12-05（压测补齐）", md)
        self.assertIn("https://example.com/minutes/2026-11-30", md)
        self.assertIn("[superseded]", md)
        self.assertIn("~~2026-12-03~~", md)
        self.assertNotIn("CONFIDENTIAL-42", md)

        # Export in group view never includes private DM facts
        exp_grp = export_memory_view(
            self.store,
            project=str(self.repo),
            chat_type="group",
            chat_id="oc_a2",
            since_days=7,
        )
        self.assertNotIn("ONLY_IN_DM_999", exp_grp["data"]["markdown"])


if __name__ == "__main__":
    unittest.main()
