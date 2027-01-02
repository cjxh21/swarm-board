"""Full-flow E2E verification for Swarm Board v0.2:
- MCP stdio <-> CLI roundtrip (monitor wake, atomic claim race, heartbeat, finish)
- Dynamic spawn (gemini@google.com) in both one-shot and persistent modes
- Shared room messaging + monitor ping wake + cursor reads
- swarm_wait_task polling
- Circuit breakers (hop_count >= max_hops and SWARM_MAX_WAKES_PER_HOUR)
- Lease expiration auto-reclaim
- Backward-compatible v0.1 -> v0.2 SQLite schema auto-migration
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from email.message import EmailMessage
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class _McpClient:
    def __init__(self, env: dict[str, str], testcase: unittest.TestCase) -> None:
        self._tc = testcase
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "swarm_board.mcp_server"],
            cwd=str(PROJECT_ROOT),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self._req_id = 0

    def rpc(self, method: str, params: dict | None = None) -> dict:
        assert self.proc.stdin and self.proc.stdout
        self._req_id += 1
        req = {"jsonrpc": "2.0", "id": self._req_id, "method": method, "params": params or {}}
        self.proc.stdin.write(json.dumps(req) + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        if not line:
            err_text = self.proc.stderr.read() if self.proc.stderr else ""
            self._tc.fail(f"MCP server closed stdout unexpectedly; stderr={err_text}")
        return json.loads(line)

    def call_tool(self, name: str, arguments: dict) -> dict:
        resp = self.rpc("tools/call", {"name": name, "arguments": arguments})
        self._tc.assertNotIn("error", resp, f"RPC error for {name}: {resp}")
        result = resp["result"]
        self._tc.assertFalse(result.get("isError", False), f"Tool {name} returned isError: {result}")
        return json.loads(result["content"][0]["text"])

    def close(self) -> None:
        if self.proc.stdin:
            self.proc.stdin.close()
        if self.proc.stdout:
            self.proc.stdout.close()
        if self.proc.stderr:
            self.proc.stderr.close()
        self.proc.wait(timeout=5)


class SwarmBoardE2ETest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "board.sqlite3"
        self.dry_log = Path(self.tmp.name) / "wake_emails.jsonl"
        self.env = {
            **os.environ,
            "SWARM_BOARD_DB": str(self.db_path),
            "SWARM_WAKE_ENABLED": "1",
            "SWARM_SMTP_DRY_RUN": "1",
            "SWARM_SMTP_DRY_RUN_LOG": str(self.dry_log),
            "GMAIL_ADDRESS": "owner@example.com",
            "SWARM_GEMINI_EMAIL": "gemini@google.com",
            "SWARM_MAX_WAKES_PER_HOUR": "20",
            "PYTHONPATH": str(PROJECT_ROOT),
        }

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run_cli(self, *args: str, env_override: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        env = {**self.env, **(env_override or {})}
        return subprocess.run(
            [sys.executable, "-m", "swarm_board.cli", *args],
            cwd=str(PROJECT_ROOT),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def _read_dry_emails(self) -> list[dict]:
        if not self.dry_log.exists():
            return []
        return [json.loads(line) for line in self.dry_log.read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_full_agy_mcp_to_gemini_task_cli_roundtrip(self) -> None:
        """Monitor mode: MCP create -> dry-run [SWARM-RES] -> concurrent claim race -> heartbeat -> finish -> MCP get."""
        mcp = _McpClient(self.env, self)
        try:
            init_resp = mcp.rpc("initialize")
            self.assertEqual(init_resp["result"]["serverInfo"]["name"], "swarm-board")
            self.assertEqual(init_resp["result"]["serverInfo"]["version"], "0.5.0")

            tools_resp = mcp.rpc("tools/list")
            tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
            expected = {
                "swarm_spawn_cloud_agent",
                "swarm_create_task",
                "swarm_wait_task",
                "swarm_get_task",
                "swarm_retry_wake",
                "swarm_list_board",
                "swarm_cancel_task",
                "swarm_archive_tasks",
                "swarm_claim_task",
                "swarm_heartbeat_task",
                "swarm_finish_task",
                "swarm_post_message",
                "swarm_read_messages",
                "swarm_list_workers",
                "swarm_retire_worker",
                "swarm_rotate_worker",
                "swarm_get_quota",
                "swarm_set_quota",
            }
            self.assertEqual(expected, tool_names)

            created = mcp.call_tool(
                "swarm_create_task",
                {
                    "lane": "research",
                    "title": "Compare A2A and MCP boards",
                    "goal": "Summarize top 3 open-source blackboard MCP implementations.",
                    "input_ref": "docs/spec.md",
                    "priority": 10,
                },
            )
            task_id = created["task_id"]
            self.assertEqual(created["status"], "todo")
            self.assertEqual(created["wake_status"], "sent")

            emails = self._read_dry_emails()
            self.assertEqual(len(emails), 1)
            self.assertEqual(emails[0]["mode"], "monitor")
            self.assertEqual(emails[0]["from"], "owner@example.com")
            self.assertEqual(emails[0]["to"], "owner@example.com")
            self.assertIn("[SWARM-RES]", emails[0]["subject"])
            self.assertIn(task_id, emails[0]["subject"])

            # Concurrent atomic claim race
            race_results: list[dict] = []

            def worker_claim(worker_name: str) -> None:
                res = self._run_cli("--json", "claim", "--lane", "research", "--owner", worker_name)
                self.assertEqual(res.returncode, 0, res.stderr)
                race_results.append(json.loads(res.stdout))

            t1 = threading.Thread(target=worker_claim, args=("gemini-task-1",))
            t2 = threading.Thread(target=worker_claim, args=("gemini-task-2",))
            t1.start()
            t2.start()
            t1.join()
            t2.join()

            winners = [r for r in race_results if r["claimed"]]
            losers = [r for r in race_results if not r["claimed"]]
            self.assertEqual(len(winners), 1)
            self.assertEqual(len(losers), 1)
            winner_owner = winners[0]["task"]["owner"]

            hb = self._run_cli("--json", "heartbeat", "--task-id", task_id, "--owner", winner_owner, "--note", "50% done")
            self.assertEqual(hb.returncode, 0, hb.stderr)

            fn = self._run_cli(
                "--json",
                "finish",
                "--task-id",
                task_id,
                "--owner",
                winner_owner,
                "--status",
                "done",
                "--summary",
                "Compared 3 boards.",
                "--output-ref",
                "data/outputs/report.md",
            )
            self.assertEqual(fn.returncode, 0, fn.stderr)

            fetched = mcp.call_tool("swarm_get_task", {"task_id": task_id})
            self.assertEqual(fetched["status"], "done")
            self.assertEqual(fetched["output_ref"], "data/outputs/report.md")
            self.assertGreaterEqual(len(fetched["events"]), 4)
        finally:
            mcp.close()

    def test_spawn_cloud_agent_oneshot_and_persistent(self) -> None:
        """Tests gemini@google.com spawn in both one-shot and persistent modes, plus worker registry & follow-up monitor wake."""
        mcp = _McpClient(self.env, self)
        try:
            # 1. One-shot spawn
            one_shot = mcp.call_tool(
                "swarm_spawn_cloud_agent",
                {
                    "lane": "review-1",
                    "title": "一次性审查",
                    "goal": "检查方案边界条件",
                    "project": "demo-proj",
                    "room": "room-demo",
                    "persistent": False,
                },
            )
            self.assertEqual(one_shot["task"]["wake_status"], "sent")
            self.assertEqual(one_shot["task"]["wake_mode"], "spawn")
            self.assertFalse(one_shot["worker"]["persistent"])

            # 2. Persistent spawn
            pers = mcp.call_tool(
                "swarm_spawn_cloud_agent",
                {
                    "lane": "proj-alpha",
                    "title": "常驻Alpha研究员",
                    "goal": "持续配合 Alpha 项目验证",
                    "worker_prompt": "严格核对边界条件",
                    "project": "alpha",
                    "room": "room-alpha",
                    "persistent": True,
                },
            )
            worker_id = pers["worker"]["worker_id"]
            self.assertTrue(pers["worker"]["persistent"])
            self.assertEqual(pers["worker"]["status"], "spawning")
            self.assertEqual(pers["task"]["wake_status"], "sent")

            emails = self._read_dry_emails()
            self.assertEqual(len(emails), 2)
            self.assertEqual(emails[0]["mode"], "spawn")
            self.assertEqual(emails[0]["to"], "gemini@google.com")
            self.assertIn("./swarmctl claim", emails[0]["body"])
            self.assertIn("worker-status --worker-id", emails[0]["body"])

            self.assertEqual(emails[1]["mode"], "spawn")
            self.assertEqual(emails[1]["to"], "gemini@google.com")
            self.assertIn("[SWARM-PROJ-ALPHA]", emails[1]["body"])
            self.assertIn(f"worker-status --worker-id {worker_id} --status active", emails[1]["body"])
            self.assertIn("严格核对边界条件", emails[1]["body"])

            # Simulate spawned cloud Gemini Task registering itself active via CLI
            act = self._run_cli("--json", "worker-status", "--worker-id", worker_id, "--status", "active")
            self.assertEqual(act.returncode, 0, act.stderr)
            self.assertEqual(json.loads(act.stdout)["status"], "active")

            workers = mcp.call_tool("swarm_list_workers", {"lane": "proj-alpha"})
            self.assertEqual(len(workers["workers"]), 1)
            self.assertEqual(workers["workers"][0]["status"], "active")

            # Follow-up task on custom persistent lane should auto-wake via monitor mode!
            follow = mcp.call_tool(
                "swarm_create_task",
                {
                    "lane": "proj-alpha",
                    "title": "第二轮推导复核",
                    "goal": "复核离散算子",
                    "room": "room-alpha",
                    "wake_mode": "monitor",
                },
            )
            self.assertEqual(follow["wake_status"], "sent")
            emails = self._read_dry_emails()
            self.assertEqual(len(emails), 3)
            self.assertEqual(emails[2]["mode"], "monitor")
            self.assertEqual(emails[2]["to"], "owner@example.com")
            self.assertIn("[SWARM-PROJ-ALPHA]", emails[2]["subject"])
        finally:
            mcp.close()

    def test_room_messaging_and_wait_task(self) -> None:
        """Tests shared room chat with wake ping and swarm_wait_task blocking until completion."""
        mcp = _McpClient(self.env, self)
        try:
            posted = mcp.call_tool(
                "swarm_post_message",
                {
                    "room": "room-alpha",
                    "sender": "agy",
                    "body": "云端同学请先核对 API 签名",
                    "target_lane": "research",
                    "wake": True,
                },
            )
            self.assertEqual(posted["wake_status"], "sent")
            msg_id_1 = posted["message"]["id"]

            # Cloud worker replies via CLI
            rep = self._run_cli(
                "--json",
                "post",
                "--room",
                "room-alpha",
                "--sender",
                "gemini-research",
                "--body",
                "已核对，签名一致",
            )
            self.assertEqual(rep.returncode, 0, rep.stderr)

            all_msgs = mcp.call_tool("swarm_read_messages", {"room": "room-alpha"})
            self.assertEqual(len(all_msgs["messages"]), 2)

            delta_msgs = mcp.call_tool("swarm_read_messages", {"room": "room-alpha", "after_id": msg_id_1})
            self.assertEqual(len(delta_msgs["messages"]), 1)
            self.assertEqual(delta_msgs["messages"][0]["sender"], "gemini-research")

            # Test swarm_wait_task
            t = mcp.call_tool(
                "swarm_create_task",
                {
                    "lane": "local",
                    "title": "Wait test",
                    "goal": "Finish in background",
                    "wake_mode": "none",
                },
            )
            tid = t["task_id"]

            def finish_later() -> None:
                time.sleep(0.3)
                self._run_cli("--json", "claim", "--task-id", tid, "--owner", "bg-worker")
                self._run_cli(
                    "--json",
                    "finish",
                    "--task-id",
                    tid,
                    "--owner",
                    "bg-worker",
                    "--status",
                    "done",
                    "--summary",
                    "Finished async",
                )

            th = threading.Thread(target=finish_later)
            th.start()
            waited = mcp.call_tool(
                "swarm_wait_task",
                {"task_id": tid, "timeout_seconds": 5, "poll_interval": 0.1},
            )
            th.join()
            self.assertFalse(waited["timed_out"])
            self.assertEqual(waited["task"]["status"], "done")
            self.assertEqual(waited["task"]["result_summary"], "Finished async")
        finally:
            mcp.close()

    def test_circuit_breakers_hop_limit_and_hourly_rate_limit(self) -> None:
        """Verifies hard hop_count circuit breaker and per-hour wake rate limit."""
        tight_env = {**self.env, "SWARM_MAX_WAKES_PER_HOUR": "2"}
        mcp = _McpClient(tight_env, self)
        try:
            # 1. Hop limit blocks wake immediately
            hop_blocked = mcp.call_tool(
                "swarm_create_task",
                {
                    "lane": "research",
                    "title": "Hop overflow",
                    "goal": "Should not wake",
                    "hop_count": 3,
                    "max_hops": 3,
                },
            )
            self.assertEqual(hop_blocked["wake_status"], "blocked")
            self.assertIn("max_hops", hop_blocked["wake_detail"])
            self.assertEqual(len(self._read_dry_emails()), 0)

            # 2. Hourly rate limit allows 2 wakes, blocks the 3rd
            w1 = mcp.call_tool("swarm_create_task", {"lane": "research", "title": "W1", "goal": "G1"})
            w2 = mcp.call_tool("swarm_create_task", {"lane": "research", "title": "W2", "goal": "G2"})
            w3 = mcp.call_tool("swarm_create_task", {"lane": "research", "title": "W3", "goal": "G3"})
            self.assertEqual(w1["wake_status"], "sent")
            self.assertEqual(w2["wake_status"], "sent")
            self.assertEqual(w3["wake_status"], "blocked")
            self.assertIn("hourly wake limit", w3["wake_detail"])
            self.assertEqual(len(self._read_dry_emails()), 2)
        finally:
            mcp.close()

    def test_lease_expiration_auto_reclaim(self) -> None:
        c = self._run_cli("--json", "create", "--lane", "ops", "--title", "Lease test", "--goal", "Verify reclaim", "--no-wake")
        self.assertEqual(c.returncode, 0, c.stderr)
        task_id = json.loads(c.stdout)["task_id"]

        cl1 = self._run_cli("--json", "claim", "--lane", "ops", "--owner", "crashed-worker", "--lease", "1")
        self.assertTrue(json.loads(cl1.stdout)["claimed"])

        time.sleep(1.2)

        cl2 = self._run_cli("--json", "claim", "--lane", "ops", "--owner", "recovery-worker", "--lease", "60")
        d2 = json.loads(cl2.stdout)
        self.assertTrue(d2["claimed"])
        self.assertEqual(d2["task"]["task_id"], task_id)
        self.assertEqual(d2["task"]["owner"], "recovery-worker")
        self.assertEqual(d2["task"]["attempt"], 2)

    def test_v01_schema_auto_migration(self) -> None:
        """Creates a legacy v0.1 SQLite DB with existing data and verifies v0.2 auto-migrates cleanly."""
        legacy_db = Path(self.tmp.name) / "legacy_v01.sqlite3"
        conn = sqlite3.connect(str(legacy_db))
        conn.executescript(
            """
            CREATE TABLE tasks (
                task_id TEXT PRIMARY KEY,
                lane TEXT NOT NULL,
                title TEXT NOT NULL,
                goal TEXT NOT NULL,
                payload TEXT NOT NULL DEFAULT '',
                input_ref TEXT NOT NULL DEFAULT '',
                output_ref TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'todo',
                priority INTEGER NOT NULL DEFAULT 0,
                created_by TEXT NOT NULL DEFAULT 'agy',
                owner TEXT,
                lease_until REAL,
                attempt INTEGER NOT NULL DEFAULT 0,
                max_attempts INTEGER NOT NULL DEFAULT 3,
                result_summary TEXT NOT NULL DEFAULT '',
                wake_status TEXT NOT NULL DEFAULT 'none',
                wake_detail TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            INSERT INTO tasks (task_id, lane, title, goal, status, created_at, updated_at)
            VALUES ('t-legacy01', 'research', 'Legacy Task', 'Keep me intact', 'done', 1000.0, 1000.0);
            """
        )
        conn.commit()
        conn.close()

        res = self._run_cli("--json", "--db", str(legacy_db), "board")
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual(len(data["tasks"]), 1)
        self.assertEqual(data["tasks"][0]["task_id"], "t-legacy01")
        self.assertEqual(data["tasks"][0]["status"], "done")
        self.assertEqual(data["tasks"][0]["max_hops"], 3)

    def test_retry_wake_and_smtp_587_fallback(self) -> None:
        """Tests swarm_retry_wake + should_wait, plus SMTP 465 timeout -> 587 STARTTLS fallback."""
        mcp = _McpClient(self.env, self)
        try:
            spawned = mcp.call_tool(
                "swarm_spawn_cloud_agent",
                {
                    "lane": "retry-lane",
                    "title": "Retry spawn test",
                    "goal": "Test retry-wake preserves persistent worker info",
                    "persistent": True,
                },
            )
            self.assertTrue(spawned["should_wait"])
            tid = spawned["task"]["task_id"]
            wid = spawned["worker"]["worker_id"]

            retried = mcp.call_tool("swarm_retry_wake", {"task_id": tid})
            self.assertTrue(retried["should_wait"])
            self.assertEqual(retried["wake_status"], "sent")
            emails = self._read_dry_emails()
            self.assertEqual(len(emails), 2)
            self.assertEqual(emails[1]["to"], "gemini@google.com")
            self.assertIn(f"worker-status --worker-id {wid} --status active", emails[1]["body"])
        finally:
            mcp.close()

        # Direct unit test of 465 SSL timeout -> 587 STARTTLS automatic fallback
        sys.path.insert(0, str(PROJECT_ROOT))
        from swarm_board.db import SwarmBoard
        from swarm_board.wake import _deliver_email

        board = SwarmBoard(self.db_path)
        msg = EmailMessage()
        msg["From"] = "owner@example.com"
        msg["To"] = "gemini@google.com"
        msg["Subject"] = "Fallback Test"
        msg.set_content("hello")

        sent_calls: list[tuple[str, int]] = []

        class _FakeStartTLSServer:
            def __init__(self, host: str, port: int, timeout: float = 20) -> None:
                self.host = host
                self.port = port

            def __enter__(self) -> "_FakeStartTLSServer":
                return self

            def __exit__(self, *exc: object) -> None:
                return None

            def ehlo(self) -> None:
                return None

            def starttls(self, context: object = None) -> None:
                return None

            def login(self, addr: str, pwd: str) -> None:
                return None

            def send_message(self, m: EmailMessage) -> None:
                sent_calls.append((self.host, self.port))

        env_patch = {
            "SWARM_SMTP_DRY_RUN": "0",
            "SWARM_SMTP_PROXY": "direct",
            "GMAIL_ADDRESS": "owner@example.com",
            "GMAIL_APP_PASSWORD": "test-app-password",
            "SWARM_SMTP_RETRIES": "3",
            "SWARM_SMTP_RETRY_DELAY": "0",
        }
        with (
            mock.patch.dict(os.environ, env_patch, clear=False),
            mock.patch("smtplib.SMTP_SSL", side_effect=TimeoutError("timed out")),
            mock.patch("smtplib.SMTP", side_effect=_FakeStartTLSServer),
        ):
            status, detail = _deliver_email(board, msg, mode="spawn", task_id="t-fallback")

        self.assertEqual(status, "sent")
        self.assertIn("starttls:587", detail)
        self.assertIn("attempt=2", detail)
        self.assertEqual(sent_calls, [("smtp.gmail.com", 587)])

    def test_multi_device_bridge_routing_and_http_mcp_server(self) -> None:
        """Tests SWARM_BOARD_BRIDGE + SWARM_BRIDGE_ALIASES / devices.json routing and HTTP MCP server E2E."""
        devices_file = Path(self.tmp.name) / "devices.json"
        devices_file.write_text(
            json.dumps(
                {
                    "default_bridge": "Gemini Bridge Server",
                    "aliases": {
                        "laptop": "Gemini Bridge Laptop",
                        "server": "Gemini Bridge Server",
                    },
                }
            ),
            encoding="utf-8",
        )
        server_env = {
            **self.env,
            "SWARM_BOARD_BRIDGE": "Gemini Bridge Server",
            "SWARM_BOARD_DIR": "/srv/swarm-board",
            "SWARM_DEVICES_FILE": str(devices_file),
            "SWARM_BRIDGE_ALIASES": "gpu=Gemini Bridge GPU,worker=Gemini Bridge Worker",
        }
        res = self._run_cli(
            "--json",
            "spawn",
            "--lane",
            "gpu-render",
            "--title",
            "GPU生图任务",
            "--goal",
            "在 gpu 节点上生成角色设定图",
            "--target-bridge",
            "gpu",
            env_override=server_env,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        data = json.loads(res.stdout)
        self.assertEqual(data["task"]["target_bridge"], "Gemini Bridge GPU")
        self.assertEqual(data["worker"]["target_bridge"], "Gemini Bridge GPU")
        emails = self._read_dry_emails()
        self.assertEqual(len(emails), 1)
        self.assertIn("@Gemini Bridge Server", emails[0]["body"])
        self.assertIn("/srv/swarm-board", emails[0]["body"])
        self.assertIn("@Gemini Bridge GPU 在目标机器上执行具体操作", emails[0]["body"])

        # Start real Streamable HTTP MCP server on an ephemeral localhost port with Bearer token auth
        sys.path.insert(0, str(PROJECT_ROOT))
        from swarm_board.db import SwarmBoard
        from swarm_board.http_server import create_http_server

        board = SwarmBoard(self.db_path)
        token = "secret-tailscale-token"
        server = create_http_server(board, host="127.0.0.1", port=0, token=token)
        port = server.server_address[1]
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()
        try:
            with mock.patch.dict(os.environ, server_env, clear=False):
                # 1. GET /health (no auth required)
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as resp:
                    health = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(health["ok"])
                self.assertEqual(health["version"], "0.5.0")
                self.assertEqual(health["board_bridge"], "Gemini Bridge Server")

                # 2. POST /mcp without token -> 401
                unauth_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/mcp",
                    data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(unauth_req, timeout=5)
                self.assertEqual(ctx.exception.code, 401)

                # 3. POST /mcp with Bearer token -> initialize + swarm_create_task + swarm_get_task
                def post_rpc(payload: dict) -> dict:
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/mcp",
                        data=json.dumps(payload).encode("utf-8"),
                        headers={
                            "Content-Type": "application/json",
                            "Authorization": f"Bearer {token}",
                        },
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return json.loads(resp.read().decode("utf-8"))

                init_r = post_rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
                self.assertEqual(init_r["result"]["serverInfo"]["version"], "0.5.0")

                create_r = post_rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {
                            "name": "swarm_create_task",
                            "arguments": {
                                "lane": "research",
                                "title": "HTTP MCP task",
                                "goal": "Verify cross-device HTTP MCP",
                                "target_bridge": "laptop",
                            },
                        },
                    }
                )
                created_task = json.loads(create_r["result"]["content"][0]["text"])
                self.assertEqual(created_task["target_bridge"], "Gemini Bridge Laptop")
                self.assertEqual(created_task["wake_status"], "sent")
                self.assertTrue(created_task["should_wait"])

                get_r = post_rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {
                            "name": "swarm_get_task",
                            "arguments": {"task_id": created_task["task_id"]},
                        },
                    }
                )
                fetched_task = json.loads(get_r["result"]["content"][0]["text"])
                self.assertEqual(fetched_task["task_id"], created_task["task_id"])
                self.assertEqual(fetched_task["target_bridge"], "Gemini Bridge Laptop")

                # 4. POST /quota -> GET /quota -> MCP swarm_get_quota
                quota_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/quota",
                    data=json.dumps(
                        {
                            "five_hour_pct": 88.0,
                            "five_hour_reset": "1h33m",
                            "weekly_pct": 19.0,
                            "weekly_reset": "4d16h",
                            "plan": "pro",
                            "source": "browser-ext",
                        }
                    ).encode("utf-8"),
                    headers={
                        "Content-Type": "application/json",
                        "Authorization": f"Bearer {token}",
                    },
                    method="POST",
                )
                with urllib.request.urlopen(quota_req, timeout=5) as qresp:
                    qdata = json.loads(qresp.read().decode("utf-8"))
                self.assertEqual(qdata["advisory"], "caution_5h_high")
                self.assertEqual(qdata["account_snapshot"]["five_hour_pct"], 88.0)
                self.assertGreaterEqual(qdata["local_usage"]["wakes_last_1h"], 2)

                mcp_q = post_rpc(
                    {
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {"name": "swarm_get_quota", "arguments": {}},
                    }
                )
                mcp_qdata = json.loads(mcp_q["result"]["content"][0]["text"])
                self.assertEqual(mcp_qdata["account_snapshot"]["weekly_pct"], 19.0)
                self.assertEqual(mcp_qdata["advisory"], "caution_5h_high")
        finally:
            server.shutdown()
            server.server_close()
            th.join(timeout=3)

    def test_v04_task_and_worker_lifecycle(self) -> None:
        """Tests one-shot auto-stop, persistent stats, retire-worker SHUTDOWN email, rotate-worker handoff, cancel, and archive."""
        # 1. One-shot worker auto-stops when its task finishes
        sp_once = self._run_cli(
            "--json",
            "spawn",
            "--lane",
            "oneshot-check",
            "--title",
            "Quick check",
            "--goal",
            "Verify one-shot worker auto-stops",
        )
        self.assertEqual(sp_once.returncode, 0, sp_once.stderr)
        d_once = json.loads(sp_once.stdout)
        wid_once = d_once["worker"]["worker_id"]
        tid_once = d_once["task"]["task_id"]

        cl = self._run_cli("--json", "claim", "--lane", "oneshot-check", "--owner", wid_once)
        self.assertEqual(cl.returncode, 0, cl.stderr)
        fn = self._run_cli("--json", "finish", "--task-id", tid_once, "--owner", wid_once, "--status", "done", "--summary", "ok")
        self.assertEqual(fn.returncode, 0, fn.stderr)

        wlist = json.loads(self._run_cli("--json", "workers", "--lane", "oneshot-check").stdout)["workers"]
        self.assertEqual(len(wlist), 1)
        self.assertEqual(wlist[0]["status"], "stopped")
        self.assertEqual(wlist[0]["tasks_completed"], 1)
        self.assertIsNotNone(wlist[0]["retired_at_iso"])

        # 2. Persistent worker tracks tasks_completed + last_seen_at and supports graceful retire + rotate
        sp_p = self._run_cli(
            "--json",
            "spawn",
            "--lane",
            "pa-core",
            "--title",
            "Init PA core worker",
            "--goal",
            "Maintain PA core",
            "--room",
            "pa-hub",
            "--project",
            "pa",
            "--target-bridge",
            "nas",
            "--persistent",
        )
        self.assertEqual(sp_p.returncode, 0, sp_p.stderr)
        d_p = json.loads(sp_p.stdout)
        wid_p = d_p["worker"]["worker_id"]
        tid_p = d_p["task"]["task_id"]

        self._run_cli("--json", "worker-status", "--worker-id", wid_p, "--status", "active")
        self._run_cli("--json", "claim", "--lane", "pa-core", "--owner", wid_p)
        self._run_cli("--json", "finish", "--task-id", tid_p, "--owner", wid_p, "--status", "done", "--summary", "ready")

        w_pa = json.loads(self._run_cli("--json", "workers", "--lane", "pa-core").stdout)["workers"][0]
        self.assertEqual(w_pa["status"], "active")
        self.assertEqual(w_pa["tasks_completed"], 1)
        self.assertIsNotNone(w_pa["last_seen_at_iso"])

        # Rotate persistent worker -> retires old with SHUTDOWN email + spawns new handoff worker
        rot_res = self._run_cli("--json", "rotate-worker", "--worker-id", wid_p, "--reason", "context full")
        self.assertEqual(rot_res.returncode, 0, rot_res.stderr)
        rot = json.loads(rot_res.stdout)
        self.assertEqual(rot["retired"]["worker"]["status"], "retiring")
        self.assertEqual(rot["retired"]["wake_status"], "sent")
        self.assertEqual(rot["new_worker"]["lane"], "pa-core")
        self.assertEqual(rot["new_worker"]["room"], "pa-hub")
        self.assertEqual(rot["handoff_task"]["wake_status"], "sent")

        emails = self._read_dry_emails()
        shutdown_emails = [e for e in emails if e["mode"] == "shutdown"]
        self.assertEqual(len(shutdown_emails), 1)
        self.assertIn(f"SHUTDOWN {wid_p}", shutdown_emails[0]["subject"])
        self.assertIn("schedules:mark_completed", shutdown_emails[0]["body"])
        self.assertIn(f"--worker-id {wid_p} --status stopped", shutdown_emails[0]["body"])

        # Simulate old worker confirming shutdown
        self._run_cli("--json", "worker-status", "--worker-id", wid_p, "--status", "stopped")
        w_old = [w for w in json.loads(self._run_cli("--json", "workers", "--lane", "pa-core").stdout)["workers"] if w["worker_id"] == wid_p][0]
        self.assertEqual(w_old["status"], "stopped")

        # 3. Cancel & Archive tasks off the active board
        c_res = self._run_cli("--json", "cancel", "--task-id", rot["handoff_task"]["task_id"], "--reason", "test cancel")
        self.assertEqual(c_res.returncode, 0, c_res.stderr)
        self.assertEqual(json.loads(c_res.stdout)["status"], "cancelled")

        ar_res = self._run_cli("--json", "archive")
        self.assertEqual(ar_res.returncode, 0, ar_res.stderr)
        ar = json.loads(ar_res.stdout)
        self.assertEqual(ar["archived_count"], 3)

        active_board = json.loads(self._run_cli("--json", "board").stdout)
        self.assertEqual(len(active_board["tasks"]), 0)
        full_board = json.loads(self._run_cli("--json", "board", "--include-archived").stdout)
        self.assertEqual(len(full_board["tasks"]), 3)

    def test_dynamic_aliases_json_and_init_wizard(self) -> None:
        """Tests JSON SWARM_BRIDGE_ALIASES parsing and non-interactive ./swarmctl init wizard."""
        sys.path.insert(0, str(PROJECT_ROOT))
        from swarm_board.wake import normalize_bridge_name

        with mock.patch.dict(
            os.environ,
            {
                "SWARM_BRIDGE_ALIASES": '{"dev": "Gemini Bridge Dev", "edge": "@Gemini Bridge Edge"}',
            },
            clear=False,
        ):
            self.assertEqual(normalize_bridge_name("dev"), "Gemini Bridge Dev")
            self.assertEqual(normalize_bridge_name("EDGE"), "Gemini Bridge Edge")
            self.assertEqual(normalize_bridge_name("Custom Bridge"), "Custom Bridge")

        out_dir = Path(self.tmp.name) / "init_out"
        res = self._run_cli(
            "--json",
            "init",
            "--non-interactive",
            "--output-dir",
            str(out_dir),
            "--board-bridge",
            "Gemini Bridge Server",
            "--gmail",
            "user@example.com",
            "--aliases",
            "laptop=Gemini Bridge Laptop,server=Gemini Bridge Server",
            "--mode",
            "http",
            "--server-url",
            "http://100.64.0.10:17630/mcp",
            "--http-token",
            "demo-token",
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        payload = json.loads(res.stdout)
        self.assertEqual(payload["board_bridge"], "Gemini Bridge Server")
        self.assertTrue((out_dir / ".env").is_file())
        self.assertTrue((out_dir / "devices.json").is_file())
        self.assertTrue((out_dir / "mcp_config.example.json").is_file())

        devices = json.loads((out_dir / "devices.json").read_text(encoding="utf-8"))
        self.assertEqual(devices["aliases"]["laptop"], "Gemini Bridge Laptop")

        mcp_cfg = json.loads((out_dir / "mcp_config.example.json").read_text(encoding="utf-8"))
        self.assertEqual(mcp_cfg["mcpServers"]["swarm-board"]["serverUrl"], "http://100.64.0.10:17630/mcp")
        self.assertEqual(mcp_cfg["mcpServers"]["swarm-board"]["headers"]["Authorization"], "Bearer demo-token")
        self.assertIn("codexTomlExample", mcp_cfg)
        self.assertIn("geminiCliExample", mcp_cfg)

    def test_parent_hop_auto_increment_and_lead_worker_spawn_email(self) -> None:
        """Verifies parent_task_id auto-increments hop_count and labels Lead L0 vs Worker L1+."""
        from swarm_board.db import SwarmBoard
        from swarm_board.wake import build_spawn_email

        board = SwarmBoard(self.db_path)
        lead = board.create_task(
            lane="lead-test",
            title="Lead task",
            goal="Coordinate workers",
            wake_mode="spawn",
            max_hops=3,
        )
        self.assertEqual(lead["hop_count"], 0)
        lead_msg = build_spawn_email(lead, "user@example.com")
        self.assertIn("Swarm Lead [lead-test]", lead_msg["Subject"])
        self.assertIn("L0", lead_msg.get_content())

        # Omit hop_count when parent_task_id is provided -> should auto-derive hop=1
        worker = board.create_task(
            lane="worker-test",
            title="Leaf worker",
            goal="Execute leaf work",
            wake_mode="spawn",
            parent_task_id=lead["task_id"],
            max_hops=3,
        )
        self.assertEqual(worker["hop_count"], 1)
        worker_msg = build_spawn_email(worker, "user@example.com")
        self.assertIn("Swarm Worker L1 [worker-test]", worker_msg["Subject"])
        self.assertIn("严禁再创建/派生任何子 Agent", worker_msg.get_content())

        # Missing parent_task_id should still yield hop >= 1
        orphan = board.create_task(
            lane="orphan-test",
            title="Orphan worker",
            goal="Fallback hop check",
            wake_mode="spawn",
            parent_task_id="t-nonexistent",
        )
        self.assertGreaterEqual(orphan["hop_count"], 1)

    def test_parent_barrier_callback_on_finish(self) -> None:
        """Server-side finish callback waits until all children finish, then sends once and dedupes."""
        from swarm_board.db import SwarmBoard
        from swarm_board.wake import maybe_callback_parent_on_finish

        board = SwarmBoard(self.db_path)
        lead = board.create_task(
            lane="lead-cb",
            title="Lead callback test",
            goal="Register subject:[SWARM-LEAD-TEST99] monitor",
            wake_mode="spawn",
            max_hops=3,
        )
        c1 = board.create_task(
            lane="w1",
            title="Worker 1",
            goal="Part 1",
            parent_task_id=lead["task_id"],
        )
        c2 = board.create_task(
            lane="w2",
            title="Worker 2",
            goal="Part 2",
            parent_task_id=lead["task_id"],
        )

        # First child done while c2 is actively running -> still waiting
        board.claim_task(task_id=c2["task_id"], owner="w2")
        c1 = board.update_task(task_id=c1["task_id"], status="done", result_summary="ok1")
        st1, d1 = maybe_callback_parent_on_finish(board, c1, force_wake=True)
        self.assertEqual(st1, "waiting")
        self.assertIn("1/2", d1)

        # Second child done -> triggers barrier callback (mocked _deliver_email, no real SMTP)
        from unittest.mock import patch

        c2 = board.update_task(task_id=c2["task_id"], status="done", result_summary="ok2")
        with patch("swarm_board.wake._deliver_email", return_value=("dry_run", "mocked")) as mock_send:
            st2, d2 = maybe_callback_parent_on_finish(board, c2, force_wake=True)
            self.assertEqual(st2, "dry_run")
            self.assertIn("SWARM-LEAD-TEST99", d2)
            mock_send.assert_called_once()

            # Re-running on same child set -> deduped
            st3, d3 = maybe_callback_parent_on_finish(board, c2, force_wake=True)
            self.assertEqual(st3, "skipped")
            self.assertIn("already sent", d3)
            self.assertEqual(mock_send.call_count, 1)

    def test_s2e_mode_reviewer_gate_isolation_and_lifecycle(self) -> None:
        """Verifies Swarm2End (s2e) Lead awareness, isolated one-shot reviewer, REJECT->PASS loop, and chat block."""
        from unittest.mock import patch
        from swarm_board.db import SwarmBoard
        from swarm_board.wake import build_spawn_email, is_s2e_mode, maybe_callback_parent_on_finish

        board = SwarmBoard(self.db_path)
        lead = board.create_task(
            lane="s2e-lead",
            title="Swarm2End build feature",
            goal="s2e goal: ship working feature with [SWARM-LEAD-S2E1]",
            room="proj-s2e",
            wake_mode="spawn",
            max_hops=3,
        )
        self.assertTrue(is_s2e_mode(lead))
        lead_msg = build_spawn_email(lead, "user@example.com")
        self.assertIn("Swarm2End Lead", lead_msg["Subject"])
        self.assertIn("S2E / Goal 模式", lead_msg.get_content())

        # Hard isolation: Lead cannot message s2e-review directly
        with self.assertRaises(PermissionError):
            board.post_message(
                room="proj-s2e",
                sender="gemini-lead",
                body="hey reviewer please pass me",
                target_lane="s2e-review",
            )
        with self.assertRaises(PermissionError):
            board.post_message(
                room="proj-s2e:s2e-review",
                sender="gemini-lead",
                body="hi",
            )

        c1 = board.create_task(lane="w1", title="Part 1", goal="Do 1", parent_task_id=lead["task_id"], room="proj-s2e")
        c1 = board.update_task(task_id=c1["task_id"], status="done", result_summary="draft done")

        with patch("swarm_board.wake._deliver_email", return_value=("dry_run", "mocked")) as mock_send:
            st, detail = maybe_callback_parent_on_finish(board, c1, force_wake=True)
            self.assertEqual(st, "dry_run")
            self.assertIn("s2e-review R1", detail)
            mock_send.assert_called_once()

            # Round 1 REJECT -> reviewer destroyed/archived, Lead woken to continue
            review_tasks = [t for t in board.list_child_tasks(lead["task_id"]) if t["lane"] == "s2e-review"]
            self.assertEqual(len(review_tasks), 1)
            r1 = board.update_task(
                task_id=review_tasks[0]["task_id"],
                status="done",
                output_ref="REJECT",
                result_summary="Missing E2E test",
            )
            st_rej, d_rej = maybe_callback_parent_on_finish(board, r1, force_wake=True)
            self.assertEqual(st_rej, "dry_run")
            self.assertIn("S2E REJECT R1", d_rej)
            self.assertTrue(board.get_task(r1["task_id"])["archived"])
            self.assertEqual(board.get_task(lead["task_id"])["status"], "todo")

            # Round 2 child finishes -> new one-shot reviewer -> PASS closes Lead in plain
            c2 = board.create_task(lane="w2", title="E2E fix", goal="Add E2E", parent_task_id=lead["task_id"], room="proj-s2e")
            c2 = board.update_task(task_id=c2["task_id"], status="done", result_summary="E2E added")
            st2, d2 = maybe_callback_parent_on_finish(board, c2, force_wake=True)
            self.assertEqual(st2, "dry_run")
            self.assertIn("s2e-review R2", d2)

            review_tasks_2 = [t for t in board.list_child_tasks(lead["task_id"]) if t["lane"] == "s2e-review"]
            self.assertEqual(len(review_tasks_2), 1)
            r2 = board.update_task(
                task_id=review_tasks_2[0]["task_id"],
                status="done",
                output_ref="PASS",
                result_summary="功能已完工并通过全部 E2E 测试，可以直接使用。",
            )
            st_pass, d_pass = maybe_callback_parent_on_finish(board, r2, force_wake=True)
            self.assertEqual(st_pass, "dry_run")
            self.assertIn("S2E PASS", d_pass)
            self.assertTrue(board.get_task(r2["task_id"])["archived"])
            lead_after = board.get_task(lead["task_id"])
            self.assertEqual(lead_after["status"], "done")
            self.assertIn("功能已完工", lead_after["result_summary"])


if __name__ == "__main__":
    unittest.main()
