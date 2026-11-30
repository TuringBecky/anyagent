"""Unit tests covering project identity, T5 (trust/conflicts/tombstones), and T6 (search/purge/recovery)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from btw_memory.agy_hook import read_agy_transcript_delta
from btw_memory.config import load_config
from btw_memory.ingest import ingest_turn_settled, render_snapshot, session_open
from btw_memory.project import ProjectResolutionError, resolve_project_root, resolve_unique_project
from btw_memory.review import run_worker_once
from btw_memory.store import MemoryStore
from btw_memory.tools import ToolContext, execute_memory_tool, execute_session_search


def _mk_git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(path), "init", "-q"], check=True)
    return Path(os.path.realpath(path))


class TestCoreUnit(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.home = self.base / "mem_home"
        self.repo = _mk_git_repo(self.base / "repo_a")
        self.cfg = load_config(self.home)
        self.store = MemoryStore(self.cfg)
        self.store.init_db()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_project_resolution_symlink_and_non_git(self) -> None:
        sub = self.repo / "src" / "pkg"
        sub.mkdir(parents=True)
        link = self.base / "repo_a_link"
        link.symlink_to(self.repo)

        p1 = resolve_project_root(sub, self.cfg)
        p2 = resolve_project_root(link, self.cfg)
        self.assertEqual(p1, str(self.repo))
        self.assertEqual(p1, p2)

        non_git = self.base / "plain_dir"
        non_git.mkdir()
        with self.assertRaises(ProjectResolutionError) as ctx:
            resolve_project_root(non_git, self.cfg)
        self.assertEqual(ctx.exception.code, "UNREGISTERED_WORKSPACE")

        # Registering non-git dir in config.toml succeeds
        (self.home / "config.toml").write_text(
            f'[archive]\nregistered_workspaces = ["{non_git}"]\n',
            encoding="utf-8",
        )
        cfg2 = load_config(self.home)
        self.assertEqual(resolve_project_root(non_git, cfg2), os.path.realpath(non_git))

        # Multi-root ambiguity is rejected
        repo_b = _mk_git_repo(self.base / "repo_b")
        with self.assertRaises(ProjectResolutionError) as ctx2:
            resolve_unique_project([self.repo, repo_b], self.cfg)
        self.assertEqual(ctx2.exception.code, "AMBIGUOUS_WORKSPACE")

        # Zero-env auto-discovery of <repo>/.btw-memory from subdirectory
        local_mem = self.repo / ".btw-memory"
        local_mem.mkdir()
        old_env_btw = os.environ.pop("BTW_MEMORY_HOME", None)
        old_env_legacy = os.environ.pop("AGENT_MEMORY_HOME", None)
        try:
            auto_cfg = load_config(None, workspace=sub)
            self.assertEqual(auto_cfg.home, Path(os.path.realpath(local_mem)))
        finally:
            if old_env_btw is not None:
                os.environ["BTW_MEMORY_HOME"] = old_env_btw
            if old_env_legacy is not None:
                os.environ["AGENT_MEMORY_HOME"] = old_env_legacy

    def test_t5_evidence_conflicts_secrets_and_anti_resurrection(self) -> None:
        session_open(self.store, {"host": "pi", "session": "s1", "workspace": str(self.repo), "private": False})
        ctx = ToolContext(
            host="pi",
            native_id="s1",
            project=str(self.repo),
            live_messages=(
                {"entry": "u1", "role": "user", "text": "这个仓库统一用 pnpm"},
            ),
            current_turn_key="u1",
        )

        # Missing or fabricated evidence rejected
        r_no_ev = execute_memory_tool(
            self.store,
            ctx,
            {"action": "put", "scope": "project", "key": "package.manager", "value": "pnpm", "expected_rev": 0},
        )
        self.assertFalse(r_no_ev["ok"])
        self.assertEqual(r_no_ev["error"]["code"], "NO_EVIDENCE")

        r_fake_ev = execute_memory_tool(
            self.store,
            ctx,
            {
                "action": "put",
                "scope": "project",
                "key": "package.manager",
                "value": "pnpm",
                "expected_rev": 0,
                "evidence": {"quote": "根本没说过这句话"},
            },
        )
        self.assertFalse(r_fake_ev["ok"])
        self.assertEqual(r_fake_ev["error"]["code"], "NO_EVIDENCE")

        # Secret rejected
        r_secret = execute_memory_tool(
            self.store,
            ctx,
            {
                "action": "put",
                "scope": "project",
                "key": "api.token",
                "value": "sk-" + "0123456789abcdef01234567",
                "expected_rev": 0,
                "evidence": {"quote": "这个仓库统一用 pnpm"},
            },
        )
        self.assertFalse(r_secret["ok"])
        self.assertEqual(r_secret["error"]["code"], "SECRET_REJECTED")

        # Valid create -> rev 1
        r_ok = execute_memory_tool(
            self.store,
            ctx,
            {
                "action": "put",
                "scope": "project",
                "key": "package.manager",
                "value": "pnpm",
                "expected_rev": 0,
                "evidence": {"quote": "这个仓库统一用 pnpm"},
            },
        )
        self.assertTrue(r_ok["ok"])
        self.assertEqual(r_ok["data"]["rev"], 1)
        self.assertEqual(r_ok["data"]["source"]["entry"], "u1")

        # Duplicate identical value does not bump rev
        r_dup = execute_memory_tool(
            self.store,
            ctx,
            {
                "action": "put",
                "scope": "project",
                "key": "package.manager",
                "value": "pnpm",
                "expected_rev": 1,
                "evidence": {"quote": "这个仓库统一用 pnpm"},
            },
        )
        self.assertTrue(r_dup["ok"])
        self.assertEqual(r_dup["data"]["status"], "unchanged")
        self.assertEqual(r_dup["data"]["rev"], 1)

        # Wrong expected_rev -> CONFLICT
        r_conf = execute_memory_tool(
            self.store,
            ctx,
            {
                "action": "put",
                "scope": "project",
                "key": "package.manager",
                "value": "yarn",
                "expected_rev": 0,
                "evidence": {"quote": "这个仓库统一用 pnpm"},
            },
        )
        self.assertFalse(r_conf["ok"])
        self.assertEqual(r_conf["error"]["code"], "CONFLICT")

        # Forget -> tombstone rev 2, removed from rendered snapshot
        r_forget = execute_memory_tool(
            self.store,
            ctx,
            {"action": "forget", "scope": "project", "key": "package.manager", "expected_rev": 1},
        )
        self.assertTrue(r_forget["ok"])
        self.assertEqual(r_forget["data"]["rev"], 2)
        snap = render_snapshot(self.store, project=str(self.repo))["snapshot"]
        self.assertNotIn("package.manager", snap)

        # Background review with stale rev=1 MUST NOT resurrect forgotten tombstone
        for i in range(1, 11):
            ingest_turn_settled(
                self.store,
                {
                    "v": 1,
                    "event": "turn_settled",
                    "host": "pi",
                    "session": "s1",
                    "workspace": str(self.repo),
                    "turn_key": f"u{i}",
                    "outcome": "complete",
                    "private": False,
                    "messages": [{"entry": f"u{i}", "role": "user", "text": "这个仓库统一用 pnpm"}],
                },
            )

        def stale_reviewer(_snap, _facts, _limits):
            return {
                "ops": [
                    {
                        "action": "put",
                        "scope": "project",
                        "key": "package.manager",
                        "value": "pnpm",
                        "expected_rev": 1,
                        "source_entry": "u1",
                        "quote": "这个仓库统一用 pnpm",
                    }
                ],
                "usage": {"input_tokens": 10, "output_tokens": 5},
                "route": "fake",
            }

        wres = run_worker_once(self.store, reviewer_mode="fake", custom_reviewer=stale_reviewer)
        self.assertEqual(wres["processed"], 1)
        self.assertEqual(wres["results"][0]["writes"], 0)
        self.assertEqual(wres["results"][0]["conflicts"], 1)
        snap_after = render_snapshot(self.store, project=str(self.repo))["snapshot"]
        self.assertNotIn("package.manager", snap_after)

    def test_t6_short_zh_search_duplicate_messages_halfline_and_purge(self) -> None:
        # Two identical user messages MUST NOT be collapsed
        ingest_turn_settled(
            self.store,
            {
                "v": 1,
                "event": "turn_settled",
                "host": "pi",
                "session": "s_dup",
                "workspace": str(self.repo),
                "turn_key": "u1",
                "outcome": "complete",
                "private": False,
                "messages": [
                    {"entry": "u1", "role": "user", "text": "接口报错超时了"},
                    {"entry": "a1", "role": "assistant", "text": "收到，排查超时原因"},
                ],
            },
        )
        ingest_turn_settled(
            self.store,
            {
                "v": 1,
                "event": "turn_settled",
                "host": "pi",
                "session": "s_dup",
                "workspace": str(self.repo),
                "turn_key": "u2",
                "outcome": "complete",
                "private": False,
                "messages": [
                    {"entry": "u2", "role": "user", "text": "接口报错超时了"},
                ],
            },
        )

        # Save a memory sourced from u1
        ctx = ToolContext(host="pi", native_id="s_dup", project=str(self.repo))
        mres = execute_memory_tool(
            self.store,
            ctx,
            {
                "action": "put",
                "scope": "project",
                "key": "debug.timeout",
                "value": "需关注接口超时",
                "expected_rev": 0,
                "evidence": {"entry": "u1", "quote": "超时"},
            },
        )
        self.assertTrue(mres["ok"])

        # Short 2-char Chinese query "超时" works via instr() fallback and returns both messages
        sres = execute_session_search(self.store, ctx, {"query": "超时", "limit": 5})
        self.assertTrue(sres["ok"])
        entries = [h["entry"] for h in sres["data"]["hits"]]
        self.assertIn("u1", entries)
        self.assertIn("u2", entries)

        # Rebuild FTS keeps search intact
        rb = self.store.rebuild_fts()
        self.assertTrue(rb["rebuilt"])
        sres_long = execute_session_search(self.store, ctx, {"query": "排查超时原因", "limit": 5})
        self.assertEqual(len(sres_long["data"]["hits"]), 1)

        # Purge session removes messages, FTS hits, invalidates sole-source memory, and blocks re-import
        pres = self.store.purge_session(host="pi", native_id="s_dup", project=str(self.repo))
        self.assertEqual(pres["deleted_messages"], 3)
        self.assertEqual(pres["invalidated_memories"], 1)
        self.assertEqual(execute_session_search(self.store, ctx, {"query": "超时"})["data"]["hits"], [])
        self.assertNotIn("debug.timeout", render_snapshot(self.store, project=str(self.repo))["snapshot"])

        reimp = ingest_turn_settled(
            self.store,
            {
                "v": 1,
                "event": "turn_settled",
                "host": "pi",
                "session": "s_dup",
                "workspace": str(self.repo),
                "turn_key": "u3",
                "outcome": "complete",
                "private": False,
                "messages": [{"entry": "u3", "role": "user", "text": "不应再导入"}],
            },
        )
        self.assertTrue(reimp["data"].get("ignored"))
        self.assertEqual(reimp["data"].get("reason"), "session_purged")

        # Half-written trailing line in Agy transcript does not corrupt cursor
        tf = self.base / "transcript_full.jsonl"
        line1 = json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "第一句完整消息"}) + "\n"
        half_line2 = '{"step_index": 1, "type": "PLANNER_RESPO'
        tf.write_text(line1 + half_line2, encoding="utf-8")

        d1 = read_agy_transcript_delta(str(tf), start_offset=0, last_step_index=-1)
        self.assertTrue(d1["ok"])
        self.assertEqual(len(d1["messages"]), 1)
        self.assertEqual(d1["cursor"]["offset"], len(line1.encode("utf-8")))

        # Complete line2 and re-read from cursor
        full_line2 = json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "content": "第二句补齐了"}) + "\n"
        tf.write_text(line1 + full_line2, encoding="utf-8")
        d2 = read_agy_transcript_delta(
            str(tf),
            start_offset=d1["cursor"]["offset"],
            last_step_index=d1["cursor"]["last_step_index"],
            file_inode=d1["cursor"]["inode"],
        )
        self.assertTrue(d2["ok"])
        self.assertEqual(len(d2["messages"]), 1)
        self.assertEqual(d2["messages"][0]["text"], "第二句补齐了")


if __name__ == "__main__":
    unittest.main()
