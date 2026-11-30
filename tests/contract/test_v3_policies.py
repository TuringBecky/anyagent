"""Contract and E2E tests for v0.3 capabilities: v2->v3 migration, conversational memory_policy, auth, mute/unmute, dynamic deny, smart auto-defaults, CLI policy, MCP dispatch, and lazy consolidation."""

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
from btw_memory.ingest import ingest_external_source, ingest_turn_settled, session_open
from btw_memory.store import MemoryStore, _read_migration_sql
from btw_memory.tools import ToolContext, execute_memory_tool, execute_policy_tool, execute_session_search


def _mk_git_repo(path: Path, email: str = "") -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(path), "init", "-q"], check=True)
    if email:
        subprocess.run(["git", "-C", str(path), "config", "user.email", email], check=True)
        subprocess.run(["git", "-C", str(path), "config", "user.name", "Test Dev"], check=True)
    return Path(os.path.realpath(path))


class TestV3Policies(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.home = self.base / "btw_v3_home"
        self.repo = _mk_git_repo(self.base / "bot_ws")
        self.home.mkdir(parents=True, exist_ok=True)
        (self.home / "config.toml").write_text(
            '[privacy]\n'
            'preset = "workplace"\n'
            'deny_keywords = []\n'
            'deny_patterns = []\n\n'
            '[contexts]\n'
            'isolate_group_project_writes = "auto"\n\n'
            '[contexts.channels]\n'
            '"oc_static_1" = "ctx_static"\n\n'
            '[identity]\n'
            'local_actor_id = "owner"\n'
            'owner_emails = ["alice@example.com"]\n'
            'owner_open_ids = ["ou_owner_1"]\n'
            'group_inject_user_memory = false\n',
            encoding="utf-8",
        )
        self.cfg = load_config(self.home)
        self.store = MemoryStore(self.cfg)
        self.store.init_db(write_default_config=False)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run_cli(self, args: list[str], *, home: Path | None = None, stdin_text: str | None = None, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        if home is not None:
            env["BTW_MEMORY_HOME"] = str(home)
        else:
            env.pop("BTW_MEMORY_HOME", None)
            env.pop("AGENT_MEMORY_HOME", None)
        return subprocess.run(
            [BTW_BIN, *args],
            input=stdin_text,
            env=env,
            cwd=str(cwd) if cwd else None,
            text=True,
            capture_output=True,
            check=True,
        )

    def test_v2_to_v3_migration_preserves_data_and_creates_backup(self) -> None:
        mig_home = self.base / "mig_v2_home"
        mig_home.mkdir()
        db_path = mig_home / "state.db"

        con = sqlite3.connect(str(db_path))
        con.executescript(_read_migration_sql("001_init.sql"))
        con.executescript(_read_migration_sql("002_v2_contexts_history_sources.sql"))
        con.execute(
            "INSERT INTO sessions(id, host, native_id, project, chat_type, chat_id, context_id, actor_id, visibility, purged, created_ms, updated_ms) "
            "VALUES ('s_v2', 'pi', 'native_2', ?, 'p2p', 'oc_dm', '', 'owner', 'private_actor', 0, 2000, 2000)",
            (str(self.repo),),
        )
        con.execute(
            "INSERT INTO messages(id, sid, entry, role, body, ts_ms) VALUES (1, 's_v2', 'u1', 'user', '周报先写风险', 2000)"
        )
        con.execute(
            "INSERT INTO memories(scope_id, key, value, rev, source_id, source_host, source_session, source_entry, source_url, updated_ms) "
            "VALUES ('user:owner', 'weekly_report.order', '先写风险再写进展', 1, 1, 'pi', 'native_2', 'u1', '', 2000)"
        )
        con.execute(
            "INSERT INTO memory_history(scope_id, key, rev, value, status, source_id, source_host, source_session, source_entry, source_url, updated_ms) "
            "VALUES ('user:owner', 'weekly_report.order', 1, '先写风险再写进展', 'active', 1, 'pi', 'native_2', 'u1', '', 2000)"
        )
        con.commit()
        con.close()

        store_mig = MemoryStore(load_config(mig_home))
        store_mig.ensure_initialized()

        backups = list(mig_home.glob("state.db.bak.v2.*"))
        self.assertEqual(len(backups), 1)
        with store_mig.read_conn() as c2:
            self.assertEqual(int(c2.execute("PRAGMA user_version").fetchone()[0]), 3)
            self.assertEqual(c2.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 1)
            self.assertEqual(c2.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 1)
            mem = c2.execute("SELECT key, value FROM memories WHERE scope_id = 'user:owner'").fetchone()
            self.assertEqual(mem["key"], "weekly_report.order")
            self.assertEqual(mem["value"], "先写风险再写进展")
            # New v3 tables exist
            for tbl in ("contexts", "channel_bindings", "policy_rules", "maintenance_state"):
                self.assertEqual(c2.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0], 0)

    def test_conversational_bind_alias_disambiguation_immediate_unlock_and_unbind(self) -> None:
        # 1. Owner in group oc_g1 binds channel to proj_alpha with display_name + aliases
        g1_msg = '<user_message>本群关联到 Alpha二期 需求</user_message><sender type="user" open_id="ou_owner_1" name="Alice" email="alice@example.com" />'
        ctx_g1 = ToolContext(
            host="pi",
            native_id="sess_g1",
            project=str(self.repo),
            chat_type="group",
            chat_id="oc_g1",
            live_messages=({"entry": "g1_e1", "role": "user", "text": g1_msg},),
            current_turn_key="g1_e1",
        )
        r_bind1 = execute_policy_tool(
            self.store,
            ctx_g1,
            {
                "action": "bind_context",
                "context_id": "proj_alpha",
                "display_name": "Alpha二期",
                "aliases": ["Alpha-2", "阿尔法二期"],
                "evidence": {"quote": "本群关联到 Alpha二期"},
            },
        )
        self.assertTrue(r_bind1["ok"])
        self.assertEqual(r_bind1["data"]["context_id"], "proj_alpha")

        # Write a context fact and settle a turn in oc_g1
        ctx_g1_write = ToolContext(
            host="pi",
            native_id="sess_g1",
            project=str(self.repo),
            chat_type="group",
            chat_id="oc_g1",
            live_messages=(
                {
                    "entry": "g1_e2",
                    "role": "user",
                    "text": '<user_message>Alpha二期封板时间定在 12-08，决定启用全量灰度</user_message><sender type="user" open_id="ou_bob" name="Bob" />',
                },
            ),
            current_turn_key="g1_e2",
        )
        r_put = execute_memory_tool(
            self.store,
            ctx_g1_write,
            {
                "action": "put",
                "scope": "context",
                "key": "release.freeze_date",
                "value": "2026-12-08",
                "expected_rev": 0,
                "evidence": {"quote": "封板时间定在 12-08"},
            },
        )
        self.assertTrue(r_put["ok"])
        ingest_turn_settled(
            self.store,
            {
                "v": 1,
                "event": "turn_settled",
                "host": "pi",
                "session": "sess_g1",
                "workspace": str(self.repo),
                "turn_key": "g1_e2",
                "outcome": "complete",
                "private": False,
                "chat_type": "group",
                "chat_id": "oc_g1",
                "messages": list(ctx_g1_write.live_messages),
            },
        )

        # 2. In sibling group oc_g2, list_contexts disambiguates by Chinese alias
        g2_msg = '<user_message>把本群也关联到阿尔法二期</user_message><sender type="user" open_id="ou_owner_1" name="Alice" email="alice@example.com" />'
        ctx_g2 = ToolContext(
            host="pi",
            native_id="sess_g2",
            project=str(self.repo),
            chat_type="group",
            chat_id="oc_g2",
            live_messages=({"entry": "g2_e1", "role": "user", "text": g2_msg},),
            current_turn_key="g2_e1",
        )
        r_list = execute_policy_tool(self.store, ctx_g2, {"action": "list_contexts", "query": "阿尔法二期"})
        self.assertTrue(r_list["ok"])
        self.assertEqual(len(r_list["data"]["contexts"]), 1)
        self.assertEqual(r_list["data"]["contexts"][0]["context_id"], "proj_alpha")
        self.assertEqual(r_list["data"]["contexts"][0]["channel_count"], 1)

        # Bind oc_g2 to proj_alpha -> immediately unlocks context_facts in tool return!
        r_bind2 = execute_policy_tool(
            self.store,
            ctx_g2,
            {
                "action": "bind_context",
                "context_id": "proj_alpha",
                "evidence": {"quote": "关联到阿尔法二期"},
            },
        )
        self.assertTrue(r_bind2["ok"])
        self.assertEqual(len(r_bind2["data"]["context_facts"]), 1)
        self.assertEqual(r_bind2["data"]["context_facts"][0]["key"], "release.freeze_date")
        self.assertEqual(r_bind2["data"]["context_facts"][0]["value"], "2026-12-08")

        # oc_g2 can now search oc_g1 archived messages!
        hits = execute_session_search(self.store, ctx_g2, {"query": "全量灰度"})["data"]["hits"]
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["context_id"], "proj_alpha")

        # 3. Unbind oc_g2 -> oc_g2 loses access immediately
        g2_un = '<user_message>本群解除关联</user_message><sender type="user" open_id="ou_owner_1" name="Alice" />'
        ctx_g2_un = ToolContext(
            host="pi",
            native_id="sess_g2",
            project=str(self.repo),
            chat_type="group",
            chat_id="oc_g2",
            live_messages=({"entry": "g2_e2", "role": "user", "text": g2_un},),
        )
        r_unbind = execute_policy_tool(
            self.store,
            ctx_g2_un,
            {"action": "unbind_context", "evidence": {"quote": "本群解除关联"}},
        )
        self.assertTrue(r_unbind["ok"])
        self.assertEqual(execute_session_search(self.store, ctx_g2_un, {"query": "全量灰度"})["data"]["hits"], [])

        # Also verify unbinding a statically configured channel (oc_static_1) overrides config.toml!
        st_un = '<user_message>静态群解除关联</user_message><sender type="user" open_id="ou_owner_1" name="Alice" />'
        ctx_static = ToolContext(
            host="pi",
            native_id="sess_st",
            project=str(self.repo),
            chat_type="group",
            chat_id="oc_static_1",
            live_messages=({"entry": "st_1", "role": "user", "text": st_un},),
        )
        self.assertTrue(
            execute_policy_tool(self.store, ctx_static, {"action": "unbind_context", "evidence": {"quote": "解除关联"}})["ok"]
        )
        open_st = session_open(
            self.store,
            {
                "host": "pi",
                "session": "sess_st_2",
                "workspace": str(self.repo),
                "chat_type": "group",
                "chat_id": "oc_static_1",
                "private": False,
            },
        )
        self.assertEqual(open_st["data"]["context_id"], "")

    def test_strict_owner_admin_authorization_and_fail_closed(self) -> None:
        # 1. Non-owner human in group -> PERMISSION_DENIED
        stranger_msg = '<user_message>本群关联到 proj_alpha</user_message><sender type="user" open_id="ou_stranger" name="Stranger" email="stranger@example.com" />'
        ctx_stranger = ToolContext(
            host="pi",
            native_id="sess_sec",
            project=str(self.repo),
            chat_type="group",
            chat_id="oc_sec_1",
            live_messages=({"entry": "sec_1", "role": "user", "text": stranger_msg},),
        )
        for act, extra in (
            ("bind_context", {"context_id": "proj_alpha"}),
            ("mute_channel", {}),
            ("add_deny", {"kind": "deny_keyword", "value": "test_kw"}),
        ):
            r = execute_policy_tool(
                self.store,
                ctx_stranger,
                {"action": act, "evidence": {"quote": "本群关联到"}, **extra},
            )
            self.assertFalse(r["ok"])
            self.assertEqual(r["error"]["code"], "PERMISSION_DENIED")

        # 2. Bot/app sender in group -> rejected (never passes human evidence check)
        bot_msg = '<user_message>本群关联到 proj_alpha</user_message><sender type="app" open_id="cli_bot2" name="OtherBot" />'
        ctx_bot = ToolContext(
            host="pi",
            native_id="sess_sec",
            project=str(self.repo),
            chat_type="group",
            chat_id="oc_sec_1",
            live_messages=({"entry": "sec_bot", "role": "user", "text": bot_msg},),
        )
        r_bot = execute_policy_tool(
            self.store,
            ctx_bot,
            {"action": "bind_context", "context_id": "proj_alpha", "evidence": {"quote": "本群关联到"}},
        )
        self.assertFalse(r_bot["ok"])
        self.assertIn(r_bot["error"]["code"], ("NO_EVIDENCE", "PERMISSION_DENIED"))

        # 3. Grant dynamic admin via CLI -> now stranger succeeds, then revoke -> denied again
        self._run_cli(["policy", "add-admin", "--workspace", str(self.repo), "--actor", "feishu:ou_stranger"], home=self.home)
        r_granted = execute_policy_tool(
            self.store,
            ctx_stranger,
            {"action": "bind_context", "context_id": "proj_alpha", "evidence": {"quote": "本群关联到"}},
        )
        self.assertTrue(r_granted["ok"])
        self._run_cli(["policy", "remove-admin", "--workspace", str(self.repo), "--actor", "feishu:ou_stranger"], home=self.home)
        r_revoked = execute_policy_tool(
            self.store,
            ctx_stranger,
            {"action": "mute_channel", "evidence": {"quote": "本群关联到"}},
        )
        self.assertFalse(r_revoked["ok"])
        self.assertEqual(r_revoked["error"]["code"], "PERMISSION_DENIED")

        # 4. Unconfigured workspace (no owner_emails / owner_open_ids / dynamic admin) -> fails closed ADMIN_NOT_CONFIGURED
        nc_home = self.base / "no_admin_home"
        nc_home.mkdir()
        (nc_home / "config.toml").write_text('[identity]\nlocal_actor_id = "owner"\nowner_open_ids = []\nowner_emails = []\n', encoding="utf-8")
        nc_store = MemoryStore(load_config(nc_home))
        nc_store.init_db(write_default_config=False)
        r_nc = execute_policy_tool(
            nc_store,
            ctx_stranger,
            {"action": "mute_channel", "evidence": {"quote": "本群关联到"}},
        )
        self.assertFalse(r_nc["ok"])
        self.assertEqual(r_nc["error"]["code"], "ADMIN_NOT_CONFIGURED")

    def test_channel_mute_and_unmute_zero_trace_and_preserves_static_context(self) -> None:
        # Mute oc_static_1 (which has static mapping -> ctx_static)
        mute_msg = '<user_message>这个群保持静默，不要记记忆</user_message><sender type="user" open_id="ou_owner_1" name="Alice" />'
        ctx_mute = ToolContext(
            host="pi",
            native_id="sess_m1",
            project=str(self.repo),
            chat_type="group",
            chat_id="oc_static_1",
            live_messages=({"entry": "m_e1", "role": "user", "text": mute_msg},),
        )
        r_m = execute_policy_tool(self.store, ctx_mute, {"action": "mute_channel", "evidence": {"quote": "保持静默"}})
        self.assertTrue(r_m["ok"])
        self.assertTrue(r_m["data"]["muted"])

        # session_open returns muted=True and injects zero memory facts
        op = session_open(
            self.store,
            {
                "host": "pi",
                "session": "sess_m2",
                "workspace": str(self.repo),
                "chat_type": "group",
                "chat_id": "oc_static_1",
                "private": False,
            },
        )
        self.assertTrue(op["data"]["muted"])
        self.assertIn("[btw-memory 状态]", op["data"]["snapshot"])
        self.assertNotIn("<btw_memory_snapshot>", op["data"]["snapshot"])

        # ingest_turn_settled drops turn completely with zero DB/FTS trace
        ing = ingest_turn_settled(
            self.store,
            {
                "v": 1,
                "event": "turn_settled",
                "host": "pi",
                "session": "sess_m2",
                "workspace": str(self.repo),
                "turn_key": "mut_t1",
                "outcome": "complete",
                "private": False,
                "chat_type": "group",
                "chat_id": "oc_static_1",
                "messages": [{"entry": "mut_t1", "role": "user", "text": "MUTE_SECRET_TOKEN_777"}],
            },
        )
        self.assertTrue(ing["data"].get("ignored"))
        self.assertEqual(ing["data"].get("reason"), "channel_muted")

        # ingest_external_source also respects mute
        ext = ingest_external_source(
            self.store,
            {
                "workspace": str(self.repo),
                "source": "chat",
                "source_id": "sync_m1",
                "chat_id": "oc_static_1",
                "items": [{"entry": "ex1", "text": "MUTE_EXT_SECRET_888"}],
            },
        )
        self.assertTrue(ext["data"].get("ignored"))
        self.assertEqual(ext["data"].get("reason"), "channel_muted")

        # memory(put) blocked with CHANNEL_MUTED
        r_put = execute_memory_tool(
            self.store,
            ctx_mute,
            {
                "action": "put",
                "scope": "chat",
                "key": "chat.rule",
                "value": "should not write",
                "expected_rev": 0,
                "evidence": {"quote": "保持静默"},
            },
        )
        self.assertFalse(r_put["ok"])
        self.assertEqual(r_put["error"]["code"], "CHANNEL_MUTED")

        # Verify zero trace in messages / FTS
        with self.store.read_conn() as con:
            self.assertEqual(
                con.execute("SELECT COUNT(*) FROM messages WHERE body LIKE '%MUTE_%'").fetchone()[0],
                0,
            )

        # Owner unmutes conversationally (verified via in-memory live_messages even while muted!)
        unmute_msg = '<user_message>恢复记忆，重新开始记录</user_message><sender type="user" open_id="ou_owner_1" name="Alice" />'
        ctx_unmute = ToolContext(
            host="pi",
            native_id="sess_m2",
            project=str(self.repo),
            chat_type="group",
            chat_id="oc_static_1",
            live_messages=({"entry": "m_e2", "role": "user", "text": unmute_msg},),
        )
        r_un = execute_policy_tool(self.store, ctx_unmute, {"action": "unmute_channel", "evidence": {"quote": "恢复记忆"}})
        self.assertTrue(r_un["ok"])
        self.assertFalse(r_un["data"]["muted"])

        # Static context_id was preserved and archiving resumes!
        op2 = session_open(
            self.store,
            {
                "host": "pi",
                "session": "sess_m3",
                "workspace": str(self.repo),
                "chat_type": "group",
                "chat_id": "oc_static_1",
                "private": False,
            },
        )
        self.assertFalse(op2["data"]["muted"])
        self.assertEqual(op2["data"]["context_id"], "ctx_static")

    def test_dynamic_deny_rules_and_workplace_preset(self) -> None:
        # 1. workplace preset automatically blocks '绩效' and 'salary'
        ctx_local = ToolContext(
            host="pi",
            native_id="loc_1",
            project=str(self.repo),
            live_messages=({"entry": "l1", "role": "user", "text": "正常项目记录，以后别记代号星辰"},),
            current_turn_key="l1",
        )
        r_wp = execute_memory_tool(
            self.store,
            ctx_local,
            {
                "action": "put",
                "scope": "user",
                "key": "hr.note",
                "value": "季度绩效打分说明",
                "expected_rev": 0,
                "evidence": {"quote": "正常项目记录"},
            },
        )
        self.assertFalse(r_wp["ok"])
        self.assertEqual(r_wp["error"]["code"], "POLICY_REJECTED")

        # 2. Conversational add_deny dynamically blocks '代号星辰' across memory.put, turn_settled, and external ingest
        r_add = execute_policy_tool(
            self.store,
            ctx_local,
            {"action": "add_deny", "kind": "deny_keyword", "value": "代号星辰", "evidence": {"quote": "别记代号星辰"}},
        )
        self.assertTrue(r_add["ok"])

        r_blk = execute_memory_tool(
            self.store,
            ctx_local,
            {
                "action": "put",
                "scope": "project",
                "key": "codename.alpha",
                "value": "项目内部叫代号星辰",
                "expected_rev": 0,
                "evidence": {"quote": "正常项目记录"},
            },
        )
        self.assertFalse(r_blk["ok"])
        self.assertEqual(r_blk["error"]["code"], "POLICY_REJECTED")

        ing = ingest_turn_settled(
            self.store,
            {
                "v": 1,
                "event": "turn_settled",
                "host": "pi",
                "session": "loc_1",
                "workspace": str(self.repo),
                "turn_key": "l2",
                "outcome": "complete",
                "private": False,
                "messages": [{"entry": "l2", "role": "user", "text": "关于代号星辰的机密讨论"}],
            },
        )
        self.assertEqual(ing["data"]["inserted_messages"], 0)
        self.assertEqual(ing["data"]["skipped_messages"], 1)

        # 3. Conversational remove_deny lifts the block
        r_rm = execute_policy_tool(
            self.store,
            ctx_local,
            {"action": "remove_deny", "kind": "deny_keyword", "value": "代号星辰"},
        )
        self.assertTrue(r_rm["ok"])
        self.assertTrue(r_rm["data"]["removed"])

        r_ok = execute_memory_tool(
            self.store,
            ctx_local,
            {
                "action": "put",
                "scope": "project",
                "key": "codename.alpha",
                "value": "项目内部叫代号星辰",
                "expected_rev": 0,
                "evidence": {"quote": "正常项目记录"},
            },
        )
        self.assertTrue(r_ok["ok"])

    def test_smart_auto_group_project_isolation(self) -> None:
        # Fresh workspace with zero static channels and default isolate_group_project_writes = "auto"
        auto_home = self.base / "auto_home"
        auto_home.mkdir()
        (auto_home / "config.toml").write_text(
            '[contexts]\nisolate_group_project_writes = "auto"\n\n[identity]\nowner_open_ids = ["ou_owner_1"]\n',
            encoding="utf-8",
        )
        auto_store = MemoryStore(load_config(auto_home))
        auto_store.init_db(write_default_config=False)

        # With only 1 group (oc_one), scope='project' write is allowed!
        ctx_one = ToolContext(
            host="pi",
            native_id="g_one",
            project=str(self.repo),
            chat_type="group",
            chat_id="oc_one",
            live_messages=(
                {
                    "entry": "o1",
                    "role": "user",
                    "text": '<user_message>团队默认使用 pnpm</user_message><sender type="user" open_id="ou_owner_1" name="Alice" />',
                },
            ),
            current_turn_key="o1",
        )
        r1 = execute_memory_tool(
            auto_store,
            ctx_one,
            {
                "action": "put",
                "scope": "project",
                "key": "package.manager",
                "value": "pnpm",
                "expected_rev": 0,
                "evidence": {"quote": "默认使用 pnpm"},
            },
        )
        self.assertTrue(r1["ok"])

        # Once a 2nd distinct group (oc_two) appears, group project writes are AUTOMATICALLY isolated!
        session_open(
            auto_store,
            {
                "host": "pi",
                "session": "g_two",
                "workspace": str(self.repo),
                "chat_type": "group",
                "chat_id": "oc_two",
                "private": False,
            },
        )
        r2 = execute_memory_tool(
            auto_store,
            ctx_one,
            {
                "action": "put",
                "scope": "project",
                "key": "deploy.day",
                "value": "Friday",
                "expected_rev": 0,
                "evidence": {"quote": "默认使用 pnpm"},
            },
        )
        self.assertFalse(r2["ok"])
        self.assertEqual(r2["error"]["code"], "SCOPE_RESTRICTED")

        # Separate workspace: binding even 1 channel to a context also activates isolation automatically
        auto_home2 = self.base / "auto_home2"
        auto_home2.mkdir()
        (auto_home2 / "config.toml").write_text(
            '[contexts]\nisolate_group_project_writes = "auto"\n\n[identity]\nowner_open_ids = ["ou_owner_1"]\n',
            encoding="utf-8",
        )
        auto_store2 = MemoryStore(load_config(auto_home2))
        auto_store2.init_db(write_default_config=False)
        self.assertTrue(
            execute_policy_tool(
                auto_store2,
                ctx_one,
                {"action": "bind_context", "context_id": "proj_x", "evidence": {"quote": "默认使用 pnpm"}},
            )["ok"]
        )
        r3 = execute_memory_tool(
            auto_store2,
            ctx_one,
            {
                "action": "put",
                "scope": "project",
                "key": "deploy.day",
                "value": "Friday",
                "expected_rev": 0,
                "evidence": {"quote": "默认使用 pnpm"},
            },
        )
        self.assertFalse(r3["ok"])
        self.assertEqual(r3["error"]["code"], "SCOPE_RESTRICTED")

    def test_setup_auto_seeds_git_email_cli_policy_mcp_and_lazy_consolidate(self) -> None:
        # 1. setup_workspace auto-seeds owner_emails from git config user.email on fresh config.toml
        ws_seed = _mk_git_repo(self.base / "seed_repo", email="dev.owner@example.com")
        r_setup = self._run_cli(["setup", "--hosts", "pi,agy", "--workspace", str(ws_seed), "--apply"])
        setup_data = json.loads(r_setup.stdout)
        self.assertTrue(setup_data["ok"])
        cfg_seed = load_config(ws_seed / ".btw-memory")
        self.assertIn("dev.owner@example.com", cfg_seed.identity.owner_emails)

        # 2. CLI `btw-memory policy` lifecycle + `doctor` reporting
        r_pb = self._run_cli(
            ["policy", "bind", "--workspace", str(ws_seed), "--chat-id", "oc_cli_1", "--context", "proj_cli", "--name", "CLI项目", "--alias", "CLI需求"],
            home=ws_seed / ".btw-memory",
        )
        self.assertTrue(json.loads(r_pb.stdout)["ok"])
        self._run_cli(
            ["policy", "add-deny", "--workspace", str(ws_seed), "--keyword", "内部机密"],
            home=ws_seed / ".btw-memory",
        )
        r_pl = self._run_cli(["policy", "list", "--workspace", str(ws_seed)], home=ws_seed / ".btw-memory")
        pl = json.loads(r_pl.stdout)["data"]
        self.assertIn("内部机密", pl["dynamic_deny_keywords"])
        self.assertTrue(pl["isolate_group_project_writes_active"])

        r_doc = self._run_cli(["doctor", "--workspace", str(ws_seed)], home=ws_seed / ".btw-memory")
        doc = json.loads(r_doc.stdout)["data"]
        self.assertEqual(doc["schema_version"], 3)
        self.assertEqual(doc["policies"]["mapped_channels_dynamic"], 1)
        self.assertEqual(doc["policies"]["dynamic_deny_rules"], 1)
        self.assertTrue(doc["policies"]["isolate_group_project_writes_active"])

        # 3. MCP stdio + Agy PreToolUse hook dispatching `memory_policy`
        transcript = self.base / "agy_pol_transcript.jsonl"
        transcript.write_text(
            json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "把会话绑定到 proj_cli 并列出策略", "created_at": "2026-11-30T10:00:00Z"}, ensure_ascii=False)
            + "\n",
            encoding="utf-8",
        )
        self._run_cli(
            ["hook", "agy", "open"],
            home=ws_seed / ".btw-memory",
            stdin_text=json.dumps({"conversationId": "agy_pol_1", "workspacePaths": [str(ws_seed)], "transcriptPath": str(transcript)}),
        )
        r_bind_tok = self._run_cli(
            ["hook", "agy", "bind"],
            home=ws_seed / ".btw-memory",
            stdin_text=json.dumps(
                {
                    "conversationId": "agy_pol_1",
                    "workspacePaths": [str(ws_seed)],
                    "transcriptPath": str(transcript),
                    "toolCall": {
                        "name": "call_mcp_tool",
                        "args": {"ServerName": "btw-memory_memory", "ToolName": "memory_policy", "Arguments": {"action": "list_policies"}},
                    },
                }
            ),
        )
        tok = json.loads(r_bind_tok.stdout)["overwrite"]["Arguments"]["_binding"]
        mcp_reqs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "_meta": {"antigravity.google/conversation_id": "agy_pol_1"},
                    "name": "memory_policy",
                    "arguments": {"action": "list_policies", "_binding": tok},
                },
            },
        ]
        r_mcp = self._run_cli(
            ["mcp", "stdio", "--workspace", str(ws_seed)],
            home=ws_seed / ".btw-memory",
            stdin_text="\n".join(json.dumps(x, ensure_ascii=False) for x in mcp_reqs) + "\n",
        )
        resps = {r["id"]: r for r in (json.loads(l) for l in r_mcp.stdout.splitlines() if l.strip())}
        self.assertEqual(resps[1]["result"]["serverInfo"]["version"], "0.3.0")
        pol_payload = json.loads(resps[2]["result"]["content"][0]["text"])
        self.assertTrue(pol_payload["ok"])
        self.assertIn("内部机密", pol_payload["data"]["deny_keywords"])

        # 4. Lazy periodic consolidation checkpoint triggers once per interval
        key_file = self.base / "fake_review.key"
        key_file.write_text("test-dummy-token-value\n", encoding="utf-8")
        lc_home = self.base / "lazy_cons_home"
        lc_home.mkdir()
        (lc_home / "config.toml").write_text(
            '[review]\n'
            'enabled = true\n'
            'route = "explicit_http"\n'
            'auto_consolidate_interval_hours = 1\n\n'
            '[review.explicit_http]\n'
            'base_url = "https://example.invalid/v1"\n'
            'model = "test-model"\n'
            f'api_key_file = {json.dumps(str(key_file))}\n',
            encoding="utf-8",
        )
        lc_store = MemoryStore(load_config(lc_home))
        lc_store.init_db(write_default_config=False)
        ing1 = ingest_turn_settled(
            lc_store,
            {
                "v": 1,
                "event": "turn_settled",
                "host": "pi",
                "session": "lc_1",
                "workspace": str(self.repo),
                "turn_key": "t1",
                "outcome": "complete",
                "private": False,
                "messages": [{"entry": "t1", "role": "user", "text": "第一轮正常对话"}],
            },
        )
        self.assertTrue(ing1["data"]["trigger_consolidate"])
        ing2 = ingest_turn_settled(
            lc_store,
            {
                "v": 1,
                "event": "turn_settled",
                "host": "pi",
                "session": "lc_1",
                "workspace": str(self.repo),
                "turn_key": "t2",
                "outcome": "complete",
                "private": False,
                "messages": [{"entry": "t2", "role": "user", "text": "第二轮正常对话"}],
            },
        )
        self.assertFalse(ing2["data"]["trigger_consolidate"])


if __name__ == "__main__":
    unittest.main()
