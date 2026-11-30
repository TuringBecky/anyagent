"""Offline end-to-end tests exercising bin/btw-memory CLI, setup/teardown, scripts/install.sh, Agy hooks, and MCP."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
BTW_BIN = str(ROOT / "bin" / "btw-memory")
INSTALL_SH = str(ROOT / "scripts" / "install.sh")
UNINSTALL_SH = str(ROOT / "scripts" / "uninstall.sh")


def _mk_git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "-C", str(path), "init", "-q"], check=True)
    return Path(os.path.realpath(path))


class TestOfflineE2E(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.home = self.base / "btw_memory_home"
        self.repo = _mk_git_repo(self.base / "demo_repo")
        self.env = os.environ.copy()
        self.env["BTW_MEMORY_HOME"] = str(self.home)
        self.env.pop("AGENT_MEMORY_HOME", None)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run(
        self,
        args: list[str],
        stdin_obj: dict | str | None = None,
        check: bool = True,
        env: dict[str, str] | None = None,
        cwd: str | None = None,
    ) -> subprocess.CompletedProcess:
        inp = None
        if isinstance(stdin_obj, dict):
            inp = json.dumps(stdin_obj, ensure_ascii=False)
        elif isinstance(stdin_obj, str):
            inp = stdin_obj
        return subprocess.run(
            [BTW_BIN, *args],
            input=inp,
            text=True,
            capture_output=True,
            env=env if env is not None else self.env,
            cwd=cwd,
            check=check,
        )

    def test_cli_init_doctor_install_uninstall_and_bidirectional_flow(self) -> None:
        # 1. init + doctor + --version
        r_ver = self._run(["--version"])
        self.assertIn("btw-memory", r_ver.stdout)
        r_init = self._run(["init"])
        self.assertTrue(json.loads(r_init.stdout)["ok"])
        r_doc = self._run(["doctor", "--workspace", str(self.repo)])
        doc_data = json.loads(r_doc.stdout)
        self.assertTrue(doc_data["ok"])
        self.assertTrue(doc_data["data"]["fts5_ok"])

        # 2. install dry-run & apply for Pi and Agy (workspace-scoped)
        for host in ("pi", "agy"):
            r_dry = self._run(["install", "--host", host, "--workspace", str(self.repo), "--dry-run"])
            self.assertTrue(json.loads(r_dry.stdout)["ok"])
        self.assertFalse((self.repo / ".pi/extensions/btw-memory/index.ts").exists())
        self.assertFalse((self.repo / ".agents/plugins/btw-memory/plugin.json").exists())

        for host in ("pi", "agy"):
            r_app = self._run(["install", "--host", host, "--workspace", str(self.repo), "--apply"])
            self.assertTrue(json.loads(r_app.stdout)["ok"])
        self.assertTrue((self.repo / ".pi/extensions/btw-memory/index.ts").is_file())
        self.assertTrue((self.repo / ".agents/plugins/btw-memory/hooks.json").is_file())
        self.assertTrue((self.repo / ".agents/plugins/btw-memory/mcp_config.json").is_file())

        # 3. T1 simulated Pi -> Agy via bridge + Agy hooks + stdio MCP
        self._run(
            ["bridge", "open"],
            {"host": "pi", "session": "pi_s1", "workspace": str(self.repo), "private": False},
        )
        r_put = self._run(
            ["bridge", "tool"],
            {
                "tool": "memory",
                "args": {
                    "action": "put",
                    "scope": "project",
                    "key": "package.manager",
                    "value": "pnpm",
                    "expected_rev": 0,
                    "evidence": {"quote": "这个仓库统一用 pnpm"},
                },
                "context": {
                    "host": "pi",
                    "session": "pi_s1",
                    "workspace": str(self.repo),
                    "private": False,
                    "turn_key": "u17",
                    "live_messages": [
                        {"entry": "u17", "role": "user", "text": "这个仓库统一用 pnpm，因为 CI 检查 pnpm-lock.yaml"}
                    ],
                },
            },
        )
        self.assertTrue(json.loads(r_put.stdout)["ok"])

        self._run(
            ["bridge", "ingest", "--no-spawn-worker"],
            {
                "v": 1,
                "event": "turn_settled",
                "host": "pi",
                "session": "pi_s1",
                "workspace": str(self.repo),
                "turn_key": "u17",
                "outcome": "complete",
                "private": False,
                "messages": [
                    {"entry": "u17", "role": "user", "text": "这个仓库统一用 pnpm，因为 CI 检查 pnpm-lock.yaml"},
                    {"entry": "a18", "role": "assistant", "text": "了解，统一使用 pnpm。"},
                ],
            },
        )

        # Agy SessionStart receives frozen snapshot containing package.manager=pnpm
        agy_transcript = self.base / "agy_t1.jsonl"
        agy_transcript.write_text(
            json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "这个仓库以后统一用 npm"}) + "\n",
            encoding="utf-8",
        )
        r_open = self._run(
            ["hook", "agy", "open"],
            {
                "conversationId": "agy_c1",
                "workspacePaths": [str(self.repo)],
                "transcriptPath": str(agy_transcript),
                "cwd": str(self.repo),
            },
        )
        open_out = json.loads(r_open.stdout)
        injected = open_out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("package.manager (rev=1): pnpm", injected)

        # Agy PreToolUse issues one-time _binding inside Arguments for lazy call_mcp_tool
        r_bind_search = self._run(
            ["hook", "agy", "bind"],
            {
                "conversationId": "agy_c1",
                "workspacePaths": [str(self.repo)],
                "transcriptPath": str(agy_transcript),
                "toolCall": {
                    "name": "call_mcp_tool",
                    "args": {
                        "ServerName": "btw-memory_memory",
                        "ToolName": "session_search",
                        "Arguments": {"query": "pnpm"},
                    },
                },
            },
        )
        bind_search_out = json.loads(r_bind_search.stdout)
        self.assertEqual(bind_search_out["decision"], "allow")
        search_tok = bind_search_out["overwrite"]["Arguments"]["_binding"]

        r_bind_put = self._run(
            ["hook", "agy", "bind"],
            {
                "conversationId": "agy_c1",
                "workspacePaths": [str(self.repo)],
                "transcriptPath": str(agy_transcript),
                "toolCall": {
                    "name": "call_mcp_tool",
                    "args": {
                        "ServerName": "btw-memory_memory",
                        "ToolName": "memory",
                        "Arguments": {
                            "action": "put",
                            "scope": "project",
                            "key": "package.manager",
                            "value": "npm",
                            "expected_rev": 1,
                            "evidence": {"quote": "统一用 npm"},
                        },
                    },
                },
            },
        )
        put_tok = json.loads(r_bind_put.stdout)["overwrite"]["Arguments"]["_binding"]

        # Drive stdio MCP server
        mcp_requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "_meta": {"antigravity.google/conversation_id": "agy_c1"},
                    "name": "session_search",
                    "arguments": {"query": "pnpm", "_binding": search_tok},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "_meta": {"antigravity.google/conversation_id": "agy_c1"},
                    "name": "memory",
                    "arguments": {
                        "action": "put",
                        "scope": "project",
                        "key": "package.manager",
                        "value": "npm",
                        "expected_rev": 1,
                        "evidence": {"quote": "统一用 npm"},
                        "_binding": put_tok,
                    },
                },
            },
        ]
        r_mcp = self._run(
            ["mcp", "stdio", "--workspace", str(self.repo)],
            stdin_obj="\n".join(json.dumps(x, ensure_ascii=False) for x in mcp_requests) + "\n",
        )
        resps = [json.loads(line) for line in r_mcp.stdout.splitlines() if line.strip()]
        by_id = {r["id"]: r for r in resps}
        self.assertEqual([t["name"] for t in by_id[3]["result"]["tools"]], ["memory", "session_search", "memory_policy"])

        search_payload = json.loads(by_id[4]["result"]["content"][0]["text"])
        self.assertTrue(search_payload["ok"])
        hit_entries = [h["entry"] for h in search_payload["data"]["hits"]]
        self.assertIn("u17", hit_entries)
        self.assertTrue(all(h["host"] == "pi" for h in search_payload["data"]["hits"]))

        put_payload = json.loads(by_id[5]["result"]["content"][0]["text"])
        self.assertTrue(put_payload["ok"])
        self.assertEqual(put_payload["data"]["rev"], 2)
        self.assertEqual(put_payload["data"]["source"]["host"], "agy")

        with agy_transcript.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "content": "已更新为 npm。"}) + "\n")
        r_stop = self._run(
            ["hook", "agy", "stop", "--no-spawn-worker"],
            {
                "conversationId": "agy_c1",
                "workspacePaths": [str(self.repo)],
                "transcriptPath": str(agy_transcript),
                "fullyIdle": True,
                "terminationReason": "NO_TOOL_CALL",
                "error": "",
                "continuationActive": False,
            },
        )
        self.assertEqual(json.loads(r_stop.stdout)["decision"], "stop")

        r_ctx = self._run(["context", "--workspace", str(self.repo)])
        self.assertIn("package.manager (rev=2): npm", r_ctx.stdout)
        r_srch = self._run(["search", "--workspace", str(self.repo), "--query", "npm"])
        self.assertTrue(json.loads(r_srch.stdout)["data"]["hits"])
        r_rev = self._run(["review", "status"])
        self.assertTrue(json.loads(r_rev.stdout)["ok"])
        r_wrk = self._run(["worker", "--once", "--reviewer", "fake"])
        self.assertTrue(json.loads(r_wrk.stdout)["ok"])

        for host in ("pi", "agy"):
            r_un = self._run(["uninstall", "--host", host, "--workspace", str(self.repo), "--apply"])
            self.assertTrue(json.loads(r_un.stdout)["data"]["db_preserved"])
        self.assertTrue((self.home / "state.db").is_file())
        self.assertFalse((self.repo / ".pi/extensions/btw-memory").exists())
        self.assertFalse((self.repo / ".agents/plugins/btw-memory").exists())

    def test_quick_install_setup_teardown_and_uninstall_scripts(self) -> None:
        ws = _mk_git_repo(self.base / "quick_ws")
        prefix = self.base / "bin_prefix"
        install_dir = self.base / "share_install"
        clean_env = os.environ.copy()
        clean_env.pop("BTW_MEMORY_HOME", None)
        clean_env.pop("AGENT_MEMORY_HOME", None)

        # Install + workspace bootstrap in one command (zero env vars!)
        subprocess.run(
            [
                INSTALL_SH,
                "--prefix",
                str(prefix),
                "--install-dir",
                str(install_dir),
                "--workspace",
                str(ws),
                "--hosts",
                "pi,agy",
            ],
            env=clean_env,
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertTrue((prefix / "btw-memory").is_file())
        self.assertTrue((prefix / "memctl").is_file())
        self.assertTrue((ws / ".btw-memory" / "state.db").is_file())
        self.assertTrue((ws / ".pi" / "extensions" / "btw-memory" / "index.ts").is_file())
        self.assertTrue((ws / ".agents" / "plugins" / "btw-memory" / "hooks.json").is_file())
        self.assertIn(".btw-memory/", (ws / ".gitignore").read_text(encoding="utf-8"))

        # Zero-env `btw-memory doctor` inside workspace auto-discovers .btw-memory/
        r_doc = subprocess.run(
            [str(prefix / "btw-memory"), "doctor"],
            cwd=str(ws),
            env=clean_env,
            check=True,
            capture_output=True,
            text=True,
        )
        doc = json.loads(r_doc.stdout)
        self.assertTrue(doc["ok"])
        self.assertEqual(doc["data"]["home"], os.path.realpath(ws / ".btw-memory"))

        # Uninstall script tears down adapters & binary while preserving state.db by default
        subprocess.run(
            [
                UNINSTALL_SH,
                "--prefix",
                str(prefix),
                "--install-dir",
                str(install_dir),
                "--workspace",
                str(ws),
                "--hosts",
                "pi,agy",
            ],
            env=clean_env,
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertFalse((prefix / "btw-memory").exists())
        self.assertFalse(install_dir.exists())
        self.assertFalse((ws / ".pi" / "extensions" / "btw-memory").exists())
        self.assertFalse((ws / ".agents" / "plugins" / "btw-memory").exists())
        self.assertTrue((ws / ".btw-memory" / "state.db").is_file())


if __name__ == "__main__":
    unittest.main()
