"""Contract tests covering T3 (isolation & privacy), T4 (throttling & replay), and T7 (multi-user Feishu group)."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from btw_memory.config import load_config
from btw_memory.ingest import ingest_turn_settled, render_snapshot, session_open
from btw_memory.review import review_status, run_worker_once
from btw_memory.store import MemoryStore
from btw_memory.tools import ToolContext, execute_memory_tool, execute_session_search


def _mk_git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(path), "init", "-q"], check=True)
    return Path(os.path.realpath(path))


class TestContracts(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.home = self.base / "mem_home"
        self.repo_a = _mk_git_repo(self.base / "repo_a")
        self.repo_b = _mk_git_repo(self.base / "repo_b")
        self.cfg = load_config(self.home)
        self.store = MemoryStore(self.cfg)
        self.store.init_db()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_t3_cross_project_isolation_and_private_session(self) -> None:
        # Repo A writes both project and user memory + history
        ingest_turn_settled(
            self.store,
            {
                "v": 1,
                "event": "turn_settled",
                "host": "pi",
                "session": "sa1",
                "workspace": str(self.repo_a),
                "turn_key": "u1",
                "outcome": "complete",
                "private": False,
                "messages": [
                    {"entry": "u1", "role": "user", "text": "仓库A统一用 pnpm，我看报告习惯先看结论。"},
                ],
            },
        )
        ctx_a = ToolContext(host="pi", native_id="sa1", project=str(self.repo_a))
        self.assertTrue(
            execute_memory_tool(
                self.store,
                ctx_a,
                {
                    "action": "put",
                    "scope": "project",
                    "key": "package.manager",
                    "value": "pnpm",
                    "expected_rev": 0,
                    "evidence": {"quote": "仓库A统一用 pnpm"},
                },
            )["ok"]
        )
        self.assertTrue(
            execute_memory_tool(
                self.store,
                ctx_a,
                {
                    "action": "put",
                    "scope": "user",
                    "key": "output.report_order",
                    "value": "结论在前",
                    "expected_rev": 0,
                    "evidence": {"quote": "我看报告习惯先看结论"},
                },
            )["ok"]
        )

        # Repo B sees user preference, NOT Repo A's project convention
        snap_b = render_snapshot(self.store, project=str(self.repo_b))["snapshot"]
        self.assertIn("output.report_order", snap_b)
        self.assertNotIn("package.manager", snap_b)

        # Repo B CANNOT read Repo A history even when passing exact session ID and entry ID
        ctx_b = ToolContext(host="agy", native_id="sb1", project=str(self.repo_b))
        h1 = execute_session_search(self.store, ctx_b, {"query": "pnpm"})
        self.assertEqual(h1["data"]["hits"], [])
        h2 = execute_session_search(
            self.store,
            ctx_b,
            {"host": "pi", "session": "sa1", "around_entry": "u1", "window": 2},
        )
        self.assertEqual(h2["data"]["hits"], [])

        # Private session marker leaves ZERO trace in DB, FTS, queue, or metrics
        marker = "SYNTH_PRIVATE_MARKER_998877"
        res_priv = ingest_turn_settled(
            self.store,
            {
                "v": 1,
                "event": "turn_settled",
                "host": "pi",
                "session": "s_priv",
                "workspace": str(self.repo_a),
                "turn_key": "up1",
                "outcome": "complete",
                "private": True,
                "messages": [{"entry": "up1", "role": "user", "text": marker}],
            },
        )
        self.assertTrue(res_priv["data"].get("ignored"))

        # Unknown private flag (omitted) is ALSO dropped
        res_unk = ingest_turn_settled(
            self.store,
            {
                "v": 1,
                "event": "turn_settled",
                "host": "pi",
                "session": "s_unk",
                "workspace": str(self.repo_a),
                "turn_key": "up2",
                "outcome": "complete",
                "messages": [{"entry": "up2", "role": "user", "text": marker}],
            },
        )
        self.assertTrue(res_unk["data"].get("ignored"))

        with self.store.read_conn() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM messages WHERE body LIKE ?", (f"%{marker}%",)).fetchone()[0], 0)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM sessions WHERE native_id IN ('s_priv','s_unk')").fetchone()[0], 0)
        log_file = self.home / "logs" / "metrics.jsonl"
        if log_file.is_file():
            self.assertNotIn(marker, log_file.read_text(encoding="utf-8"))

    def test_t4_throttling_duplicate_stop_and_disable_review(self) -> None:
        # 9 real user turns + duplicate deliveries -> 0 review jobs
        for i in range(1, 10):
            ev = {
                "v": 1,
                "event": "turn_settled",
                "host": "agy",
                "session": "s10",
                "workspace": str(self.repo_a),
                "turn_key": f"u{i}",
                "outcome": "complete",
                "private": False,
                "messages": [
                    {"entry": f"u{i}", "role": "user", "text": f"普通消息第 {i} 轮，没有长期规则"},
                    {"entry": f"a{i}", "role": "assistant", "text": f"好的第 {i} 轮"},
                ],
            }
            r1 = ingest_turn_settled(self.store, ev)
            r2 = ingest_turn_settled(self.store, ev)  # duplicate Stop
            self.assertEqual(r1["data"]["ordinal"], i)
            self.assertTrue(r2["data"]["deduped_turn"])
            self.assertFalse(r1["data"]["enqueued_review"])

        # Incomplete turn does NOT advance ordinal
        r_err = ingest_turn_settled(
            self.store,
            {
                "v": 1,
                "event": "turn_settled",
                "host": "agy",
                "session": "s10",
                "workspace": str(self.repo_a),
                "turn_key": "u_err",
                "outcome": "error",
                "private": False,
                "messages": [{"entry": "u_err", "role": "user", "text": "出错了"}],
            },
        )
        self.assertIsNone(r_err["data"]["ordinal"])
        self.assertEqual(review_status(self.store)["jobs"]["pending"], 0)

        # Turn 10 contains a foreground-missed durable fact -> exactly 1 review job
        ev10 = {
            "v": 1,
            "event": "turn_settled",
            "host": "agy",
            "session": "s10",
            "workspace": str(self.repo_a),
            "turn_key": "u10",
            "outcome": "complete",
            "private": False,
            "messages": [{"entry": "u10", "role": "user", "text": "以后我们构建统一用 bazel 跑测试"}],
        }
        r10a = ingest_turn_settled(self.store, ev10)
        r10b = ingest_turn_settled(self.store, ev10)
        self.assertEqual(r10a["data"]["ordinal"], 10)
        self.assertTrue(r10a["data"]["enqueued_review"])
        self.assertFalse(r10b["data"]["enqueued_review"])
        self.assertEqual(review_status(self.store)["jobs"]["pending"], 1)

        # Fake reviewer commits the missed fact
        calls = 0

        def fake_with_op(_snap, _facts, _limits):
            nonlocal calls
            calls += 1
            return {
                "ops": [
                    {
                        "action": "put",
                        "scope": "project",
                        "key": "build.tool",
                        "value": "bazel",
                        "expected_rev": 0,
                        "source_entry": "u10",
                        "quote": "统一用 bazel",
                    }
                ],
                "usage": {"input_tokens": 120, "output_tokens": 30},
                "route": "fake",
            }

        wres = run_worker_once(self.store, reviewer_mode="fake", custom_reviewer=fake_with_op)
        self.assertEqual(calls, 1)
        self.assertEqual(wres["results"][0]["writes"], 1)
        self.assertIn("build.tool (rev=1): bazel", render_snapshot(self.store, project=str(self.repo_a))["snapshot"])

        # Another 10 turns with temporary-only info -> empty ops -> 0 writes
        for i in range(11, 21):
            ingest_turn_settled(
                self.store,
                {
                    "v": 1,
                    "event": "turn_settled",
                    "host": "agy",
                    "session": "s10",
                    "workspace": str(self.repo_a),
                    "turn_key": f"u{i}",
                    "outcome": "complete",
                    "private": False,
                    "messages": [{"entry": f"u{i}", "role": "user", "text": f"这次临时试一下方案 {i}"}],
                },
            )
        wres_empty = run_worker_once(self.store, reviewer_mode="fake")
        self.assertEqual(wres_empty["processed"], 1)
        self.assertEqual(wres_empty["results"][0]["writes"], 0)

        # Disabled review config -> 0 jobs enqueued
        (self.home / "config.toml").write_text("[review]\nenabled = false\ninterval_user_turns = 2\n", encoding="utf-8")
        store_off = MemoryStore(load_config(self.home))
        for i in range(1, 5):
            r = ingest_turn_settled(
                store_off,
                {
                    "v": 1,
                    "event": "turn_settled",
                    "host": "pi",
                    "session": "s_off",
                    "workspace": str(self.repo_a),
                    "turn_key": f"x{i}",
                    "outcome": "complete",
                    "private": False,
                    "messages": [{"entry": f"x{i}", "role": "user", "text": f"msg {i}"}],
                },
            )
            self.assertFalse(r["data"]["enqueued_review"])
        self.assertEqual(review_status(store_off)["jobs"]["pending"], 0)

    def test_t7_multi_user_feishu_group_isolation(self) -> None:
        (self.home / "config.toml").write_text(
            '[identity]\nlocal_actor_id = "owner"\nowner_emails = ["alice@example.com"]\n'
            'owner_open_ids = ["on_owner_1"]\ngroup_inject_user_memory = false\n',
            encoding="utf-8",
        )
        store = MemoryStore(load_config(self.home))
        store.ensure_initialized()

        # 1. Owner P2P DM saves personal pref + private DM text
        dm_msg = (
            '<user_message>我的私人偏好是回答极简，顺便记录私人暗号 DM_SECRET_ALPHA。</user_message>'
            '<sender type="user" open_id="ou_owner_feishu" name="Alice" email="alice@example.com" />'
        )
        ingest_turn_settled(
            store,
            {
                "v": 1,
                "event": "turn_settled",
                "host": "pi",
                "session": "p2p_1",
                "workspace": str(self.repo_a),
                "turn_key": "u_dm1",
                "outcome": "complete",
                "private": False,
                "chat_type": "p2p",
                "messages": [{"entry": "u_dm1", "role": "user", "text": dm_msg}],
            },
        )
        ctx_dm = ToolContext(host="pi", native_id="p2p_1", project=str(self.repo_a), chat_type="p2p", actor_id="owner")
        r_dm = execute_memory_tool(
            store,
            ctx_dm,
            {
                "action": "put",
                "scope": "user",
                "key": "style.verbosity",
                "value": "回答极简",
                "expected_rev": 0,
                "evidence": {"quote": "回答极简"},
            },
        )
        self.assertTrue(r_dm["ok"])

        # Owner opening local CLI gets unified user preference!
        local_snap = render_snapshot(store, project=str(self.repo_a), chat_type="local", actor_id="owner")["snapshot"]
        self.assertIn("style.verbosity", local_snap)

        # 2. Multi-user Feishu Group MUST NOT inject owner's private P2P preference
        g_open = session_open(
            store,
            {
                "host": "pi",
                "session": "grp_s1",
                "workspace": str(self.repo_a),
                "chat_type": "group",
                "chat_id": "oc_team_001",
                "private": False,
            },
        )
        self.assertTrue(g_open["ok"])
        self.assertNotIn("style.verbosity", g_open["data"]["snapshot"])

        # 3. Group session_search MUST NOT see owner's P2P DM history!
        ctx_grp = ToolContext(
            host="pi",
            native_id="grp_s1",
            project=str(self.repo_a),
            chat_type="group",
            chat_id="oc_team_001",
            actor_id="",
        )
        dm_leak = execute_session_search(store, ctx_grp, {"query": "DM_SECRET_ALPHA"})
        self.assertEqual(dm_leak["data"]["hits"], [])

        # 4. Colleague B speaks in group; personal pref goes to user:feishu:ou_colleague_b, NOT owner!
        colleague_msg = (
            '<user_message>我看排查报告习惯先给结论。</user_message>'
            '<sender type="user" open_id="ou_colleague_b" name="Bob" email="bob@example.com" />'
            '<mentions><mention name="TeamBot" open_id="ou_bot_self" /></mentions>'
        )
        bot_msg = (
            '<user_message>机器人通知：统一改成 yarn。</user_message>'
            '<sender type="app" open_id="ou_other_bot" name="OtherBot" />'
        )
        ctx_grp_live = ToolContext(
            host="pi",
            native_id="grp_s1",
            project=str(self.repo_a),
            chat_type="group",
            chat_id="oc_team_001",
            actor_id="",
            live_messages=(
                {"entry": "g1", "role": "user", "text": colleague_msg},
                {"entry": "g2", "role": "user", "text": bot_msg},
            ),
            current_turn_key="g1",
        )
        r_col = execute_memory_tool(
            store,
            ctx_grp_live,
            {
                "action": "put",
                "scope": "user",
                "key": "output.report_order",
                "value": "先给结论",
                "expected_rev": 0,
                "evidence": {"quote": "先给结论"},
            },
        )
        self.assertTrue(r_col["ok"])

        # Verify Colleague B's pref is isolated from Owner!
        owner_snap = render_snapshot(store, project=str(self.repo_a), chat_type="p2p", actor_id="owner")["snapshot"]
        col_snap = render_snapshot(store, project=str(self.repo_a), chat_type="p2p", actor_id="feishu:ou_colleague_b")["snapshot"]
        self.assertNotIn("output.report_order", owner_snap)
        self.assertIn("output.report_order", col_snap)
        self.assertNotIn("style.verbosity", col_snap)

        # 5. Another bot (sender type="app") CANNOT create project or user memory
        r_bot = execute_memory_tool(
            store,
            ctx_grp_live,
            {
                "action": "put",
                "scope": "project",
                "key": "package.manager",
                "value": "yarn",
                "expected_rev": 0,
                "evidence": {"quote": "统一改成 yarn"},
            },
        )
        self.assertFalse(r_bot["ok"])
        self.assertEqual(r_bot["error"]["code"], "NO_EVIDENCE")


if __name__ == "__main__":
    unittest.main()
