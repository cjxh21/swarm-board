"""Focused tests for 0-token @monitor watchdog, /api/messages, and minimal dashboard HTML."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

from swarm_board.db import SwarmBoard
from swarm_board.http_server import create_http_server
from swarm_board.watchdog import SwarmWatchdog


class WatchdogAndUiTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self._tmp.name) / "board.db")
        self.board = SwarmBoard(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_watchdog_detects_silent_room_with_cooldown(self) -> None:
        t = self.board.create_task(
            lane="research",
            title="Audit API docs",
            goal="Check endpoints",
            room="room-alpha",
        )
        wd = SwarmWatchdog(self.board, stall_timeout_sec=300, cooldown_sec=600)

        # Immediately after creation -> not stalled
        r1 = wd.tick(now=t["updated_at"] + 60)
        self.assertEqual(r1["checked_rooms"], 1)
        self.assertEqual(len(r1["alerts"]), 0)

        # Past stall timeout -> fires exactly 1 @monitor alert
        r2 = wd.tick(now=t["updated_at"] + 360)
        self.assertEqual(len(r2["alerts"]), 1)
        self.assertEqual(r2["alerts"][0]["room"], "room-alpha")

        # Within cooldown -> does not spam
        r3 = wd.tick(now=t["updated_at"] + 500)
        self.assertEqual(len(r3["alerts"]), 0)

        # Message recorded in room as sender='monitor'
        msgs = self.board.read_messages(room="room-alpha")
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["sender"], "monitor")
        self.assertIn("[monitor]", msgs[0]["body"])

    def test_http_api_messages_and_minimal_dashboard(self) -> None:
        self.board.create_task(lane="ops", title="Deploy v3", goal="Ship minimal UI", room="room-beta")
        self.board.post_message(room="room-beta", sender="lead", body="@ops ready to ship", target_lane="ops")
        wd = SwarmWatchdog(self.board, enabled=True)
        srv = create_http_server(self.board, host="127.0.0.1", port=0, watchdog=wd)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            # GET /api/messages
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/messages?room=room-beta") as resp:
                self.assertEqual(resp.status, 200)
                data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(data["ok"])
                self.assertEqual(len(data["messages"]), 1)
                self.assertEqual(data["messages"][0]["sender"], "lead")

            # GET /api/board includes watchdog
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/board") as resp:
                bdata = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(bdata["ok"])
                self.assertIsNotNone(bdata["watchdog"])

            # GET / serves minimal Hive + Mentions dashboard
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/") as resp:
                html = resp.read().decode("utf-8")
                self.assertIn("mode-hive", html)
                self.assertIn("mode-mentions", html)
                self.assertIn("scrub-slider", html)
                self.assertIn("current-lead-link", html)
                # Unread indicator & tab badge
                self.assertIn("swarm-room-read-state", html)
                self.assertIn("room-unread-dot", html)
                self.assertIn("room-unread-badge", html)
                self.assertIn("updateDocumentTitle", html)
                # Optional desktop notification toggle & alert triggers
                self.assertIn("notify-btn", html)
                self.assertIn("swarm-notify-enabled", html)
                self.assertIn("Notification.requestPermission", html)
                self.assertIn("parseS2EReviewVerdict", html)
                self.assertIn("isLeadLane", html)
                self.assertIn("switchToRoom", html)
                # Reuse target window when opening Lead
                self.assertIn("swarm_lead_window", html)
                self.assertIn("window.open(url, LEAD_WINDOW_NAME)", html)
                self.assertIn("左右分屏", html)

            # GET /api/messages without room returns cross-room recent messages
            self.board.post_message(room="room-gamma", sender="worker", body="hello gamma", target_lane="lead")
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/messages?limit=50") as resp:
                adata = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(adata["ok"])
                rooms = {m["room"] for m in adata["messages"]}
                self.assertIn("room-beta", rooms)
                self.assertIn("room-gamma", rooms)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_s2e_anti_stall_and_lead_24h_ttl_and_session_url(self) -> None:
        w = self.board.register_worker(
            lane="demo-lead",
            prefix="[SWARM-DEMO-LEAD]",
            room="room-s2e",
            persistent=True,
            session_url="https://gemini.google.com/app/abc1234567890",
        )
        w = self.board.update_worker_status(
            w["worker_id"],
            "active",
            session_url="https://gemini.google.com/app/deadbeef1234",
        )
        self.assertEqual(w["session_url"], "https://gemini.google.com/app/deadbeef1234")

        parent = self.board.create_task(
            lane="demo-lead",
            title="S2E Demo Goal",
            goal="Ship end-to-end [SWARM-DEMO-LEAD]",
            room="room-s2e",
            s2e_mode=True,
        )
        wd = SwarmWatchdog(
            self.board,
            stall_timeout_sec=3600,
            s2e_stall_timeout_sec=300,
            cooldown_sec=600,
            lead_ttl_sec=86400,
        )
        # Strike 1 after S2E stall -> sends s2e_nudge
        r1 = wd.tick(now=parent["updated_at"] + 360)
        self.assertEqual(len(r1["s2e_nudges"]), 1)
        self.assertEqual(r1["s2e_nudges"][0]["action"], "s2e_nudge")
        self.assertEqual(len(r1["lead_handoffs"]), 0)

        # Strike 2 after cooldown -> escalates to lead_handoff
        r2 = wd.tick(now=parent["updated_at"] + 1100)
        self.assertEqual(len(r2["s2e_nudges"]), 1)
        self.assertEqual(r2["s2e_nudges"][0]["action"], "lead_handoff")

        # Past 24h TTL -> triggers lead_handoffs
        r3 = wd.tick(now=w["created_at"] + 86500)
        self.assertEqual(len(r3["lead_handoffs"]), 1)
        self.assertEqual(r3["lead_handoffs"][0]["worker_id"], w["worker_id"])


if __name__ == "__main__":
    unittest.main()
