"""Regression tests for Stage 1 red-team audit fixes (swarm-board core + web/MCP)."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from swarm_board.cli import build_parser
from swarm_board.db import SwarmBoard
from swarm_board.http_server import _read_static, create_http_server
from swarm_board.mcp_server import handle_request
from swarm_board.wake import lane_prefix, maybe_callback_parent_on_finish
from swarm_board.watchdog import SwarmWatchdog


class HardeningRegressionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "board.sqlite3"
        self.dry_log = Path(self.tmp.name) / "dry_emails.jsonl"
        self.board = SwarmBoard(self.db_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _wake_env(self, **extra: str) -> dict[str, str]:
        env = {
            "SWARM_WAKE_ENABLED": "1",
            "SWARM_SMTP_DRY_RUN": "1",
            "SWARM_SMTP_DRY_LOG": str(self.dry_log),
            "GMAIL_ADDRESS": "owner@example.com",
        }
        env.update(extra)
        return env

    # --- db.py ---
    def test_get_task_missing_raises_key_error_not_operational_error(self) -> None:
        with self.assertRaises(KeyError):
            self.board.get_task("t-does-not-exist")

    def test_list_workers_filters_by_room(self) -> None:
        self.board.register_worker(lane="lead-a", prefix="[SWARM-LEAD-A]", room="room-a")
        self.board.register_worker(lane="lead-b", prefix="[SWARM-LEAD-B]", room="room-b")
        ws = self.board.list_workers(room="room-a")
        self.assertEqual(len(ws), 1)
        self.assertEqual(ws[0]["room"], "room-a")

    def test_update_task_terminal_guard_and_single_increment(self) -> None:
        w = self.board.register_worker(lane="dev", prefix="[SWARM-DEV]", room="r1", persistent=True)
        t = self.board.create_task(lane="dev", title="T", goal="G", room="r1")
        self.board.claim_task(task_id=t["task_id"], owner=w["worker_id"])
        self.board.update_task(task_id=t["task_id"], status="done", owner=w["worker_id"], result_summary="ok")
        # Repeating done must NOT double-increment tasks_completed
        self.board.update_task(task_id=t["task_id"], status="done", owner=w["worker_id"], result_summary="ok2")
        self.assertEqual(self.board.get_worker(w["worker_id"])["tasks_completed"], 1)
        # Transitioning terminal -> failed without force must raise ValueError
        with self.assertRaises(ValueError):
            self.board.update_task(task_id=t["task_id"], status="failed", owner=w["worker_id"])

    def test_claim_callback_event_is_atomic_dedup(self) -> None:
        p = self.board.create_task(lane="lead", title="P", goal="G", room="r1")
        first = self.board.claim_callback_event(p["task_id"], event_type="callback_sent", detail="sig1")
        second = self.board.claim_callback_event(p["task_id"], event_type="callback_sent", detail="sig1")
        self.assertTrue(first)
        self.assertFalse(second)

    # --- wake.py ---
    def test_lane_prefix_normalizes_hyphen_env(self) -> None:
        with mock.patch.dict(os.environ, {"SWARM_PREFIX_MY_LANE": "[CUSTOM]"}, clear=False):
            self.assertEqual(lane_prefix("my-lane"), "[CUSTOM]")

    def test_s2e_reviewer_abnormal_finish_not_reject(self) -> None:
        parent = self.board.create_task(
            lane="lead", title="Lead [SWARM-LEAD-TEST]", goal="Do S2E", room="r-s2e", s2e_mode=True
        )
        rev = self.board.create_task(
            lane="s2e-review",
            title="S2E Review R1",
            goal="Review",
            room="r-s2e:s2e-review",
            parent_task_id=parent["task_id"],
        )
        rev = self.board.update_task(task_id=rev["task_id"], status="failed", output_ref="")
        with mock.patch.dict(os.environ, self._wake_env(), clear=False):
            status, detail = maybe_callback_parent_on_finish(self.board, rev, force_wake=True)
        self.assertEqual(status, "skipped")
        self.assertIn("abnormally", detail)
        self.assertEqual(self.board.get_task(parent["task_id"])["status"], "todo")

    def test_s2e_rework_same_child_spawns_r2(self) -> None:
        parent = self.board.create_task(
            lane="lead", title="Lead [SWARM-LEAD-R2]", goal="Do S2E", room="r-r2", s2e_mode=True
        )
        child = self.board.create_task(
            lane="dev", title="C1", goal="Work", room="r-r2", parent_task_id=parent["task_id"]
        )
        child = self.board.update_task(task_id=child["task_id"], status="done", result_summary="v1")
        with mock.patch.dict(os.environ, self._wake_env(), clear=False):
            st1, det1 = maybe_callback_parent_on_finish(self.board, child, force_wake=True)
            self.assertEqual(st1, "sent")
            self.assertIn("s2e-review R1", det1)
            # Duplicate call with same child_sig must be skipped
            st_dup, _ = maybe_callback_parent_on_finish(self.board, child, force_wake=True)
            self.assertEqual(st_dup, "skipped")
            # Record a REJECT event, then re-finish same child -> must trigger R2
            self.board.record_parent_callback_event(
                parent["task_id"], status="sent", detail="s2e_reject:t-r1:r1", actor="s2e-gate"
            )
            st2, det2 = maybe_callback_parent_on_finish(self.board, child, force_wake=True)
            self.assertEqual(st2, "sent")
            self.assertIn("s2e-review R2", det2)

    # --- watchdog.py ---
    def test_watchdog_uses_recent_messages_and_claimed_status(self) -> None:
        t = self.board.create_task(lane="dev", title="Active", goal="G", room="r-wd")
        self.board.claim_task(task_id=t["task_id"], owner="w-dev")
        # Post 60 old messages + 1 fresh message; read_messages(50) would miss the fresh one
        for i in range(60):
            self.board.post_message(room="r-wd", sender="dev", body=f"msg {i}")
        wd = SwarmWatchdog(self.board, stall_timeout_sec=30, cooldown_sec=60, enabled=False)
        res = wd.tick(now=time.time() + 5)
        self.assertEqual(res["alerts"], [])

    # --- cli.py ---
    def test_cli_accepts_trailing_json_flag(self) -> None:
        parser = build_parser()
        args = parser.parse_args(["claim", "--lane", "dev", "--owner", "w1", "--json"])
        self.assertTrue(args.json)
        args2 = parser.parse_args(["--json", "messages", "--room", "r1"])
        self.assertTrue(args2.json)

    # --- mcp_server.py ---
    def test_mcp_rejects_non_dict_requests_and_params(self) -> None:
        r1 = handle_request(self.board, ["not", "an", "object"])
        self.assertEqual(r1["error"]["code"], -32600)
        r2 = handle_request(self.board, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": "bad"})
        self.assertEqual(r2["error"]["code"], -32602)
        r3 = handle_request(
            self.board,
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "swarm_list_board", "arguments": 123}},
        )
        self.assertEqual(r3["error"]["code"], -32602)

    # --- http_server.py ---
    def test_read_static_blocks_path_traversal(self) -> None:
        self.assertIsNone(_read_static("../db.py"))
        self.assertIsNone(_read_static("../../etc/passwd"))

    def test_http_cors_csrf_and_validation(self) -> None:
        server = create_http_server(self.board, host="127.0.0.1", port=0, token="")
        port = server.server_address[1]
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()
        try:
            # 1. No wildcard CORS by default
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as resp:
                self.assertIsNone(resp.headers.get("Access-Control-Allow-Origin"))

            # 2. Cross-origin POST /api/messages -> 403
            csrf_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/messages",
                data=json.dumps({"room": "r1", "body": "hi"}).encode("utf-8"),
                headers={"Content-Type": "application/json", "Origin": "https://evil.example"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(csrf_req, timeout=5)
            self.assertEqual(ctx.exception.code, 403)

            # 3. Non-string field -> 400 REST error
            bad_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/messages",
                data=json.dumps({"room": 123, "body": "hi"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx2:
                urllib.request.urlopen(bad_req, timeout=5)
            self.assertEqual(ctx2.exception.code, 400)

            # 4. Reserved sender spoofing -> prefixed with ui:
            spoof_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/messages",
                data=json.dumps({"room": "r1", "sender": "s2e-gate", "body": "fake"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(spoof_req, timeout=5) as resp2:
                payload = json.loads(resp2.read().decode("utf-8"))
            self.assertEqual(payload["message"]["sender"], "ui:s2e-gate")

            # 5. Quota out of range -> 400
            bad_q = urllib.request.Request(
                f"http://127.0.0.1:{port}/quota",
                data=json.dumps({"five_hour_pct": 150}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx3:
                urllib.request.urlopen(bad_q, timeout=5)
            self.assertEqual(ctx3.exception.code, 400)

            # 6. Dashboard HTML contains isSafeHttpUrl guard and no inline session onclick
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as resp3:
                html = resp3.read().decode("utf-8")
            self.assertIn("function isSafeHttpUrl", html)
            self.assertNotIn("onclick=\"window.open(this.href", html)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
