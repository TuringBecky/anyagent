"""Contract and offline E2E tests for TRAE CLI (`traecli`) hooks, rollout reader, MCP binding, and installer."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
BTW_BIN = str(ROOT / "bin" / "btw-memory")

from btw_memory.config import load_config
from btw_memory.ingest import ingest_turn_settled
from btw_memory.store import MemoryStore
from btw_memory.traecli_hook import read_traecli_transcript_delta


def _mk_git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(path), "init", "-q"], check=True)
    return Path(os.path.realpath(path))


def _rollout_item_completed(ordinal: int, turn_id: str, item_type: str, item_id: str, text: str, ts: str = "2026-11-30T12:00:00.000Z") -> str:
    content_type = "text" if item_type == "UserMessage" else "Text"
    return json.dumps(
        {
            "timestamp": ts,
            "ordinal": ordinal,
            "type": "event_msg",
            "payload": {
                "type": "item_completed",
                "thread_id": "trae_sess_1",
                "turn_id": turn_id,
                "item": {
                    "type": item_type,
                    "id": item_id,
                    "content": [{"type": content_type, "text": text}],
                },
            },
        },
        ensure_ascii=False,
    )


class TestTraeCliAdapter(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.home = self.base / "btw_trae_home"
        self.repo = _mk_git_repo(self.base / "repo")
        self.store = MemoryStore(load_config(self.home))
        self.store.init_db(write_default_config=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run(
        self,
        args: list[str],
        *,
        stdin_obj: dict | str | None = None,
        home: Path | None = None,
        extra_env: dict[str, str] | None = None,
        cwd: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        if home is not None:
            env["BTW_MEMORY_HOME"] = str(home)
        else:
            env["BTW_MEMORY_HOME"] = str(self.home)
        if extra_env:
            env.update(extra_env)
        stdin_text = json.dumps(stdin_obj, ensure_ascii=False) if isinstance(stdin_obj, dict) else stdin_obj
        return subprocess.run(
            [BTW_BIN, *args],
            input=stdin_text,
            env=env,
            cwd=str(cwd) if cwd else None,
            text=True,
            capture_output=True,
            check=True,
        )

    def test_rollout_delta_incremental_halfline_and_noise_filtering(self) -> None:
        rollout = self.base / "rollout-1.jsonl"
        lines = [
            # Injected system wrappers that must be ignored
            json.dumps(
                {
                    "timestamp": "2026-11-30T12:00:00Z",
                    "ordinal": 1,
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": "<environment_context><cwd>/tmp</cwd></environment_context>"}],
                    },
                }
            ),
            # Reasoning noise that must be ignored
            json.dumps(
                {
                    "timestamp": "2026-11-30T12:00:01Z",
                    "ordinal": 2,
                    "type": "event_msg",
                    "payload": {"type": "item_completed", "turn_id": "t1", "item": {"type": "Reasoning", "id": "rs_1", "raw_content": ["secret thinking"]}},
                }
            ),
            _rollout_item_completed(3, "t1", "UserMessage", "msg_u1", "这个仓库统一用 bun"),
            _rollout_item_completed(4, "t1", "AgentMessage", "msg_a1", "好的，已切换到 bun。"),
        ]
        # Append a half-written trailing line to ensure cursor stops before it
        rollout.write_text("\n".join(lines) + "\n" + '{"timestamp":"2026-11-30T12:00:05Z","ordinal":5', encoding="utf-8")

        d1 = read_traecli_transcript_delta(str(rollout))
        self.assertTrue(d1["ok"])
        self.assertEqual([(m["entry"], m["role"]) for m in d1["messages"]], [("msg_u1", "user"), ("msg_a1", "assistant")])
        self.assertEqual(d1["latest_user_turn_key"], "t1")

        # Complete line 5 and append turn 2 -> incremental read returns ONLY new messages
        with rollout.open("wb") as f:
            f.write(("\n".join(lines) + "\n" + _rollout_item_completed(5, "t2", "UserMessage", "msg_u2", "再跑一次单测") + "\n").encode("utf-8"))

        d2 = read_traecli_transcript_delta(
            str(rollout),
            start_offset=d1["cursor"]["offset"],
            last_ordinal=d1["cursor"]["last_ordinal"],
            file_inode=d1["cursor"]["inode"],
        )
        self.assertTrue(d2["ok"])
        self.assertEqual([(m["entry"], m["role"]) for m in d2["messages"]], [("msg_u2", "user")])

    def test_bidirectional_pi_to_traecli_mcp_binding_stop_and_ephemeral(self) -> None:
        # 1. Seed a fact from Pi
        ingest_turn_settled(
            self.store,
            {
                "v": 1,
                "event": "turn_settled",
                "host": "pi",
                "session": "pi_s1",
                "workspace": str(self.repo),
                "turn_key": "u1",
                "outcome": "complete",
                "private": False,
                "messages": [
                    {"entry": "u1", "role": "user", "text": "这个仓库默认用 pnpm，因为 CI 检查 lockfile"},
                    {"entry": "a1", "role": "assistant", "text": "明白"},
                ],
            },
        )
        self._run(
            ["bridge", "tool"],
            stdin_obj={
                "tool": "memory",
                "args": {
                    "action": "put",
                    "scope": "project",
                    "key": "package.manager",
                    "value": "pnpm",
                    "expected_rev": 0,
                    "evidence": {"quote": "默认用 pnpm"},
                },
                "context": {"host": "pi", "session": "pi_s1", "workspace": str(self.repo), "private": False},
            },
        )

        # 2. Ephemeral traecli session (transcript_path: null) -> zero snapshot, zero binding, zero DB rows!
        r_eph_open = self._run(
            ["hook", "traecli", "open"],
            stdin_obj={"session_id": "eph_1", "transcript_path": None, "cwd": str(self.repo), "hook_event_name": "SessionStart"},
        )
        self.assertEqual(json.loads(r_eph_open.stdout), {})
        r_eph_bind = self._run(
            ["hook", "traecli", "bind"],
            stdin_obj={
                "session_id": "eph_1",
                "transcript_path": None,
                "cwd": str(self.repo),
                "tool_name": "mcp__btw-memory__memory",
                "tool_input": {"action": "put"},
            },
        )
        self.assertEqual(json.loads(r_eph_bind.stdout), {})
        r_eph_stop = self._run(
            ["hook", "traecli", "stop", "--no-spawn-worker"],
            stdin_obj={
                "session_id": "eph_1",
                "transcript_path": None,
                "cwd": str(self.repo),
                "turn_id": "eph_t1",
                "last_assistant_message": "SECRET_EPHEMERAL_MSG",
            },
        )
        self.assertEqual(json.loads(r_eph_stop.stdout), {})
        with self.store.read_conn() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM sessions WHERE native_id = 'eph_1'").fetchone()[0], 0)

        # 3. Persisted traecli session: SessionStart injects Pi's pnpm fact via additionalContext!
        rollout = self.base / "rollout-trae-live.jsonl"
        rollout.write_text(
            _rollout_item_completed(1, "turn_1", "UserMessage", "trae_u1", "从今天起我们统一改用 bun，因为构建速度更快") + "\n",
            encoding="utf-8",
        )
        r_open = self._run(
            ["hook", "traecli", "open"],
            stdin_obj={
                "session_id": "trae_sess_1",
                "transcript_path": str(rollout),
                "cwd": str(self.repo),
                "hook_event_name": "SessionStart",
            },
        )
        open_out = json.loads(r_open.stdout)
        self.assertEqual(open_out["hookSpecificOutput"]["hookEventName"], "SessionStart")
        self.assertIn("package.manager (rev=1): pnpm", open_out["hookSpecificOutput"]["additionalContext"])

        # 4. PreToolUse injects _binding via updatedInput for both session_search and memory
        r_bind_put = self._run(
            ["hook", "traecli", "bind"],
            stdin_obj={
                "session_id": "trae_sess_1",
                "transcript_path": str(rollout),
                "cwd": str(self.repo),
                "turn_id": "turn_1",
                "hook_event_name": "PreToolUse",
                "tool_name": "mcp__btw-memory__memory",
                "tool_input": {
                    "action": "put",
                    "scope": "project",
                    "key": "package.manager",
                    "value": "bun",
                    "expected_rev": 1,
                    "evidence": {"quote": "统一改用 bun"},
                },
            },
        )
        bind_out = json.loads(r_bind_put.stdout)
        self.assertEqual(bind_out["hookSpecificOutput"]["permissionDecision"], "allow")
        updated_put_args = bind_out["hookSpecificOutput"]["updatedInput"]
        self.assertIn("_binding", updated_put_args)

        # Unrelated non-memory tool passes through untouched
        r_bind_bash = self._run(
            ["hook", "traecli", "bind"],
            stdin_obj={
                "session_id": "trae_sess_1",
                "transcript_path": str(rollout),
                "cwd": str(self.repo),
                "tool_name": "Bash",
                "tool_input": {"command": "ls"},
            },
        )
        self.assertEqual(json.loads(r_bind_bash.stdout), {})

        # 5. Drive stdio MCP server with TRAE CLI _meta (x-codex-turn-metadata + sessionId)
        trae_meta = {
            "sessionId": "trae_sess_1",
            "threadId": "trae_sess_1",
            "x-codex-turn-metadata": {"session_id": "trae_sess_1", "turn_id": "turn_1"},
        }
        mcp_reqs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            # Call session_search via _meta fallback (no _binding) -> finds Pi's lockfile quote!
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"_meta": trae_meta, "name": "session_search", "arguments": {"query": "lockfile"}},
            },
            # Call memory(put) with PreToolUse-injected _binding -> live-syncs rollout & updates rev=1 -> rev=2!
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"_meta": trae_meta, "name": "memory", "arguments": updated_put_args},
            },
            # Call memory_policy(list_policies) via _meta -> works seamlessly!
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"_meta": trae_meta, "name": "memory_policy", "arguments": {"action": "list_policies"}},
            },
        ]
        r_mcp = self._run(
            ["mcp", "stdio", "--workspace", str(self.repo)],
            stdin_obj="\n".join(json.dumps(x, ensure_ascii=False) for x in mcp_reqs) + "\n",
        )
        by_id = {r["id"]: r for r in (json.loads(l) for l in r_mcp.stdout.splitlines() if l.strip())}
        search_res = json.loads(by_id[2]["result"]["content"][0]["text"])
        self.assertTrue(search_res["ok"])
        self.assertTrue(any(h["host"] == "pi" and h["entry"] == "u1" for h in search_res["data"]["hits"]))

        put_res = json.loads(by_id[3]["result"]["content"][0]["text"])
        self.assertTrue(put_res["ok"])
        self.assertEqual(put_res["data"]["status"], "updated")
        self.assertEqual(put_res["data"]["rev"], 2)

        pol_res = json.loads(by_id[4]["result"]["content"][0]["text"])
        self.assertTrue(pol_res["ok"])

        # 6. Stop hook archives rollout + last_assistant_message flush-race fallback + idempotent duplicate Stop!
        stop_payload = {
            "session_id": "trae_sess_1",
            "transcript_path": str(rollout),
            "cwd": str(self.repo),
            "turn_id": "turn_1",
            "hook_event_name": "Stop",
            "stop_hook_active": False,
            "last_assistant_message": "已将包管理器规则更新为 bun。",
        }
        self._run(["hook", "traecli", "stop", "--no-spawn-worker"], stdin_obj=stop_payload)
        self._run(["hook", "traecli", "stop", "--no-spawn-worker"], stdin_obj=stop_payload)

        # Verify Pi / CLI sees updated bun fact and searches traecli archived conversation with 1 deduped turn
        ctx_out = json.loads(self._run(["context", "--workspace", str(self.repo), "--json"]).stdout)["data"]
        self.assertIn("package.manager (rev=2): bun", ctx_out["snapshot"])
        search_out = json.loads(self._run(["search", "--workspace", str(self.repo), "--query", "构建速度更快"]).stdout)
        self.assertTrue(any(h["host"] == "traecli" for h in search_out["data"]["hits"]))
        with self.store.read_conn() as con:
            sid = self.store.make_sid("traecli", "trae_sess_1", str(self.repo))
            self.assertEqual(con.execute("SELECT COUNT(*) FROM turns WHERE sid = ?", (sid,)).fetchone()[0], 1)

    def test_workspace_and_global_install_uninstall_preserves_existing_user_config(self) -> None:
        # 1. Workspace install merges cleanly alongside pre-existing user hooks & MCP server
        ws = _mk_git_repo(self.base / "trae_ws")
        (ws / ".trae" / "cli").mkdir(parents=True)
        (ws / ".trae" / "cli" / "hooks.json").write_text(
            json.dumps({"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "echo user-guard"}]}]}}, indent=2),
            encoding="utf-8",
        )
        (ws / ".trae" / "mcp.json").write_text(
            json.dumps({"mcpServers": {"other_tool": {"command": "echo", "args": ["keep"]}}}, indent=2),
            encoding="utf-8",
        )

        # Dry-run doesn't mutate
        r_dry = self._run(["setup", "--hosts", "traecli", "--workspace", str(ws), "--dry-run"], home=ws / ".btw-memory")
        self.assertEqual(json.loads(r_dry.stdout)["data"]["mode"], "dry_run")
        self.assertFalse((ws / ".btw-memory" / "state.db").exists())

        # Apply twice -> idempotent, preserves other_tool & user-guard
        for _ in range(2):
            r_app = self._run(["setup", "--hosts", "traecli", "--workspace", str(ws), "--apply"], home=ws / ".btw-memory")
            self.assertTrue(json.loads(r_app.stdout)["ok"])

        hooks_data = json.loads((ws / ".trae" / "cli" / "hooks.json").read_text(encoding="utf-8"))
        self.assertEqual(len(hooks_data["hooks"]["PreToolUse"]), 2)  # user-guard + 1 btw-memory (no duplicate!)
        self.assertEqual(len(hooks_data["hooks"]["SessionStart"]), 1)
        self.assertEqual(len(hooks_data["hooks"]["Stop"]), 1)

        mcp_data = json.loads((ws / ".trae" / "mcp.json").read_text(encoding="utf-8"))
        self.assertIn("other_tool", mcp_data["mcpServers"])
        self.assertIn("btw-memory", mcp_data["mcpServers"])

        # Doctor detects workspace hooks + mcp
        r_doc = self._run(["doctor", "--workspace", str(ws)], home=ws / ".btw-memory")
        t_probe = json.loads(r_doc.stdout)["data"]["hosts"]["traecli"]
        self.assertTrue(t_probe["workspace_hooks"])
        self.assertTrue(t_probe["workspace_mcp"])

        # Teardown removes ONLY btw-memory entries, preserves user-guard, other_tool, and state.db
        r_tear = self._run(["teardown", "--hosts", "traecli", "--workspace", str(ws), "--apply"], home=ws / ".btw-memory")
        self.assertTrue(json.loads(r_tear.stdout)["ok"])
        hooks_after = json.loads((ws / ".trae" / "cli" / "hooks.json").read_text(encoding="utf-8"))
        self.assertEqual(len(hooks_after["hooks"]["PreToolUse"]), 1)
        self.assertEqual(hooks_after["hooks"]["PreToolUse"][0]["matcher"], "Bash")
        self.assertNotIn("SessionStart", hooks_after["hooks"])
        mcp_after = json.loads((ws / ".trae" / "mcp.json").read_text(encoding="utf-8"))
        self.assertEqual(list(mcp_after["mcpServers"].keys()), ["other_tool"])
        self.assertTrue((ws / ".btw-memory" / "state.db").is_file())

        # 2. Global install (isolated via TRAE_HOME) updates cli/hooks.json + traecli.toml cleanly
        fake_trae_home = self.base / "fake_trae_home"
        fake_trae_home.mkdir()
        (fake_trae_home / "traecli.toml").write_text(
            'model = "test-model"\n\n[mcp_servers.existing]\ncommand = "echo"\nargs = ["ok"]\n',
            encoding="utf-8",
        )
        trae_env = {"TRAE_HOME": str(fake_trae_home)}
        self._run(["install", "--host", "traecli", "--apply"], extra_env=trae_env)
        self._run(["install", "--host", "traecli", "--apply"], extra_env=trae_env)  # idempotent!

        toml_parsed = tomllib.loads((fake_trae_home / "traecli.toml").read_text(encoding="utf-8"))
        self.assertEqual(toml_parsed["model"], "test-model")
        self.assertIn("existing", toml_parsed["mcp_servers"])
        self.assertIn("btw-memory", toml_parsed["mcp_servers"])
        self.assertEqual(toml_parsed["mcp_servers"]["btw-memory"]["env"]["BTW_MEMORY_HOME"], str(self.home))

        r_doc_g = self._run(["doctor", "--workspace", str(ws)], extra_env=trae_env)
        tg = json.loads(r_doc_g.stdout)["data"]["hosts"]["traecli"]
        self.assertTrue(tg["global_hooks"])
        self.assertTrue(tg["global_mcp_toml"])

        # Global uninstall cleanly removes btw-memory section & hooks.json while keeping user's traecli.toml
        self._run(["uninstall", "--host", "traecli", "--apply"], extra_env=trae_env)
        toml_after = tomllib.loads((fake_trae_home / "traecli.toml").read_text(encoding="utf-8"))
        self.assertEqual(toml_after["model"], "test-model")
        self.assertIn("existing", toml_after["mcp_servers"])
        self.assertNotIn("btw-memory", toml_after["mcp_servers"])
        self.assertFalse((fake_trae_home / "cli" / "hooks.json").exists())


if __name__ == "__main__":
    unittest.main()
