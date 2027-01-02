"""End-to-end tests for zero-dependency Unified Multi-Device Hub MCP (`swarm_hub`)."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from swarm_hub.http_server import HubHttpServer
from swarm_hub.node import DeviceNodeServer
from swarm_hub.registry import DeviceRegistry


def _http_json(
    method: str,
    url: str,
    payload: dict[str, Any] | None = None,
    *,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], dict[str, Any]]:
    req_headers = {"Accept": "application/json, text/event-stream"}
    data: bytes | None = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace") if exc.fp else "{}"
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            body = {"raw": raw}
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, body


def _mcp_call(
    hub_url: str,
    tool_name: str,
    arguments: dict[str, Any],
    *,
    bearer_token: str | None = None,
    req_id: int = 1,
) -> tuple[bool, dict[str, Any]]:
    headers = {}
    if bearer_token:
        headers["Authorization"] = f"Bearer {bearer_token}"
    status, _resp_headers, resp = _http_json(
        "POST",
        f"{hub_url}/mcp",
        {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        },
        headers=headers,
    )
    assert status == 200, f"Expected HTTP 200 from /mcp, got {status}: {resp}"
    result = resp["result"]
    is_error = bool(result.get("isError", False))
    text = result["content"][0]["text"]
    return is_error, json.loads(text)


class _MockMcpHttpUpstream:
    """Minimal mock upstream HTTP MCP server (simulating an existing Gemini Bridge)."""

    def __init__(self, expected_bearer: str) -> None:
        self.expected_bearer = expected_bearer
        self.received_calls: list[dict[str, Any]] = []
        self._server = self._build()
        self.port = self._server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}/mcp"

    def _build(self) -> ThreadingHTTPServer:
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                auth = self.headers.get("Authorization", "")
                if auth != f"Bearer {outer.expected_bearer}":
                    body = json.dumps({"error": "bad_upstream_token"}).encode("utf-8")
                    self.send_response(401)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                length = int(self.headers.get("Content-Length", "0") or 0)
                req = json.loads(self.rfile.read(length).decode("utf-8"))
                method = req.get("method")
                msg_id = req.get("id")

                if method == "initialize":
                    resp = {
                        "jsonrpc": "2.0",
                        "id": msg_id,
                        "result": {
                            "protocolVersion": "2024-11-05",
                            "capabilities": {"tools": {}},
                            "serverInfo": {"name": "mock-gemini-bridge", "version": "1.0.0"},
                        },
                    }
                elif method == "tools/call":
                    params = req.get("params") or {}
                    outer.received_calls.append(params)
                    resp = {
                        "jsonrpc": "2.0",
                        "id": msg_id,
                        "result": {
                            "content": [
                                {
                                    "type": "text",
                                    "text": json.dumps(
                                        {
                                            "proxied": True,
                                            "upstream_tool": params.get("name"),
                                            "upstream_args": params.get("arguments"),
                                        }
                                    ),
                                }
                            ],
                            "isError": False,
                        },
                    }
                else:
                    resp = {"jsonrpc": "2.0", "id": msg_id, "result": {}}

                body = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Mcp-Session-Id", "mock-upstream-sess-1")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        return ThreadingHTTPServer(("127.0.0.1", 0), Handler)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()


class TestHubE2E(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root_a = Path(self.tmp.name) / "device-a-root"
        self.root_b = Path(self.tmp.name) / "device-b-root"
        self.outside_file = Path(self.tmp.name) / "secret-outside.txt"
        self.root_a.mkdir()
        self.root_b.mkdir()
        self.outside_file.write_text("TOP SECRET OUTSIDE", encoding="utf-8")

        self.admin_key = "adm_test_super_secret_key"
        self.hub_bearer = "br_hub_test_token"
        self.key_a = "devkey_a_111111"
        self.key_b = "devkey_b_222222"
        self.key_proxy = "devkey_proxy_333333"
        self.upstream_bearer = "upstream_bridge_secret_444444"

        self.upstream = _MockMcpHttpUpstream(expected_bearer=self.upstream_bearer)
        self.upstream.start()

        self.registry = DeviceRegistry(
            admin_key=self.admin_key,
            bearer_token=self.hub_bearer,
            trusted_mode=False,
            heartbeat_ttl_seconds=30.0,
        )
        self.registry.register_static(
            "bridge-c",
            {
                "type": "mcp_http",
                "url": self.upstream.url,
                "device_key": self.key_proxy,
                "bearer_token": self.upstream_bearer,
                "platform": "Windows",
                "description": "Mock Gemini Bridge upstream",
            },
        )

        self.hub = HubHttpServer(self.registry, host="127.0.0.1", port=0)
        self.hub.start_background()

        self.node_a = DeviceNodeServer(
            device_id="device-a",
            roots=[str(self.root_a)],
            host="127.0.0.1",
            port=0,
            hub_url=self.hub.url,
            device_key=self.key_a,
            description="Test Device A",
            heartbeat_interval=5.0,
        )
        self.node_b = DeviceNodeServer(
            device_id="device-b",
            roots=[str(self.root_b)],
            host="127.0.0.1",
            port=0,
            hub_url=self.hub.url,
            device_key=self.key_b,
            description="Test Device B",
            heartbeat_interval=5.0,
        )
        self.node_a.start_background()
        self.node_b.start_background()

    def tearDown(self) -> None:
        self.node_a.stop()
        self.node_b.stop()
        self.hub.stop()
        self.upstream.stop()
        self.tmp.cleanup()

    def test_01_health_and_bearer_auth(self) -> None:
        code, _h, body = _http_json("GET", f"{self.hub.url}/health")
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["online_devices"], 3)

        # /mcp without Bearer token must be rejected
        code, _h, body = _http_json(
            "POST",
            f"{self.hub.url}/mcp",
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        self.assertEqual(code, 401)
        self.assertEqual(body["error"], "unauthorized")

    def test_02_list_devices_no_key_leak(self) -> None:
        is_err, payload = _mcp_call(
            self.hub.url,
            "hub_list_devices",
            {},
            bearer_token=self.hub_bearer,
        )
        self.assertFalse(is_err)
        self.assertEqual(payload["count"], 3)
        raw_text = json.dumps(payload)
        for secret in (
            self.admin_key,
            self.hub_bearer,
            self.key_a,
            self.key_b,
            self.key_proxy,
            self.upstream_bearer,
        ):
            self.assertNotIn(secret, raw_text, f"Secret leaked in hub_list_devices: {secret}")

        ids = [d["device"] for d in payload["devices"]]
        self.assertEqual(ids, ["bridge-c", "device-a", "device-b"])

    def test_03_routing_and_allowed_roots_isolation(self) -> None:
        # Write unique files on device-a and device-b
        err, res = _mcp_call(
            self.hub.url,
            "hub_write_file",
            {"device": "device-a", "device_key": self.key_a, "path": "hello.txt", "content": "FROM_DEVICE_A"},
            bearer_token=self.hub_bearer,
        )
        self.assertFalse(err, res)

        err, res = _mcp_call(
            self.hub.url,
            "hub_write_file",
            {"device": "device-b", "device_key": self.key_b, "path": "hello.txt", "content": "FROM_DEVICE_B"},
            bearer_token=self.hub_bearer,
        )
        self.assertFalse(err, res)

        # Read back from each device and confirm separate roots
        err_a, read_a = _mcp_call(
            self.hub.url,
            "hub_read_file",
            {"device": "device-a", "device_key": self.key_a, "path": "hello.txt"},
            bearer_token=self.hub_bearer,
        )
        err_b, read_b = _mcp_call(
            self.hub.url,
            "hub_read_file",
            {"device": "device-b", "device_key": self.key_b, "path": "hello.txt"},
            bearer_token=self.hub_bearer,
        )
        self.assertFalse(err_a)
        self.assertFalse(err_b)
        self.assertEqual(read_a["content"], "FROM_DEVICE_A")
        self.assertEqual(read_b["content"], "FROM_DEVICE_B")

        # apply_patch on device-a
        err, patched = _mcp_call(
            self.hub.url,
            "hub_apply_patch",
            {
                "device": "device-a",
                "device_key": self.key_a,
                "path": "hello.txt",
                "old_text": "FROM_DEVICE_A",
                "new_text": "PATCHED_DEVICE_A",
            },
            bearer_token=self.hub_bearer,
        )
        self.assertFalse(err, patched)
        self.assertEqual(patched["edits_applied"], 1)

        # list_directory and search_files on device-a
        err, ls_res = _mcp_call(
            self.hub.url,
            "hub_list_directory",
            {"device": "device-a", "device_key": self.key_a, "path": "."},
            bearer_token=self.hub_bearer,
        )
        self.assertFalse(err)
        self.assertEqual([e["name"] for e in ls_res["entries"]], ["hello.txt"])

        err, srch_res = _mcp_call(
            self.hub.url,
            "hub_search_files",
            {"device": "device-a", "device_key": self.key_a, "query": "PATCHED_DEVICE_A"},
            bearer_token=self.hub_bearer,
        )
        self.assertFalse(err)
        self.assertEqual(len(srch_res["matches"]), 1)

        # run_command on device-b
        err, cmd_res = _mcp_call(
            self.hub.url,
            "hub_run_command",
            {"device": "device-b", "device_key": self.key_b, "command": "cat hello.txt"},
            bearer_token=self.hub_bearer,
        )
        self.assertFalse(err, cmd_res)
        self.assertEqual(cmd_res["stdout"].strip(), "FROM_DEVICE_B")

        # Path traversal outside allowed_roots MUST be blocked
        err, esc_res = _mcp_call(
            self.hub.url,
            "hub_read_file",
            {"device": "device-a", "device_key": self.key_a, "path": "../secret-outside.txt"},
            bearer_token=self.hub_bearer,
        )
        self.assertTrue(err)
        self.assertEqual(esc_res["error"], "path_out_of_bounds")
        self.assertEqual(esc_res["status"], 403)

    def test_04_git_read_on_device_a(self) -> None:
        subprocess.run(["git", "init"], cwd=self.root_a, check=True, capture_output=True)
        err, git_res = _mcp_call(
            self.hub.url,
            "hub_git_read",
            {"device": "device-a", "device_key": self.key_a, "repo_path": ".", "action": "status"},
            bearer_token=self.hub_bearer,
        )
        self.assertFalse(err, git_res)
        self.assertEqual(git_res["exit_code"], 0)

    def test_05_cross_device_key_mismatch_rejected(self) -> None:
        # Attempt to call device-b using device-a's key -> MUST fail with device_key_mismatch / 403
        err, res = _mcp_call(
            self.hub.url,
            "hub_run_command",
            {"device": "device-b", "device_key": self.key_a, "command": "echo SHOULD_NOT_RUN"},
            bearer_token=self.hub_bearer,
        )
        self.assertTrue(err)
        self.assertEqual(res["error"], "device_key_mismatch")
        self.assertEqual(res["status"], 403)

        # Missing key -> rejected
        err, res = _mcp_call(
            self.hub.url,
            "hub_list_directory",
            {"device": "device-a"},
            bearer_token=self.hub_bearer,
        )
        self.assertTrue(err)
        self.assertEqual(res["error"], "device_key_required")
        self.assertEqual(res["status"], 403)

    def test_06_dynamic_mint_key_and_expiry(self) -> None:
        # Minting without admin_key must fail
        err, res = _mcp_call(
            self.hub.url,
            "hub_mint_device_key",
            {"device": "device-a", "ttl_seconds": 60},
            bearer_token=self.hub_bearer,
        )
        self.assertTrue(err)
        self.assertEqual(res["error"], "admin_key_required")
        self.assertEqual(res["status"], 403)

        # Mint valid short-lived task key for device-a via MCP
        err, minted = _mcp_call(
            self.hub.url,
            "hub_mint_device_key",
            {"device": "device-a", "ttl_seconds": 1, "label": "task-123", "admin_key": self.admin_key},
            bearer_token=self.hub_bearer,
        )
        self.assertFalse(err, minted)
        task_key = minted["device_key"]

        # Works for device-a
        err, ok_res = _mcp_call(
            self.hub.url,
            "hub_list_directory",
            {"device": "device-a", "device_key": task_key},
            bearer_token=self.hub_bearer,
        )
        self.assertFalse(err, ok_res)

        # Rejected for device-b
        err, bad_res = _mcp_call(
            self.hub.url,
            "hub_list_directory",
            {"device": "device-b", "device_key": task_key},
            bearer_token=self.hub_bearer,
        )
        self.assertTrue(err)
        self.assertEqual(bad_res["error"], "device_key_mismatch")
        self.assertEqual(bad_res["status"], 403)

        # Wait for TTL expiration -> rejected with device_key_expired
        time.sleep(1.15)
        err, exp_res = _mcp_call(
            self.hub.url,
            "hub_list_directory",
            {"device": "device-a", "device_key": task_key},
            bearer_token=self.hub_bearer,
        )
        self.assertTrue(err)
        self.assertEqual(exp_res["error"], "device_key_expired")
        self.assertEqual(exp_res["status"], 403)

    def test_07_admin_key_and_http_mint_endpoint(self) -> None:
        # admin_key can call both device-a and device-b
        for dev in ("device-a", "device-b"):
            err, res = _mcp_call(
                self.hub.url,
                "hub_list_directory",
                {"device": dev, "device_key": self.admin_key},
                bearer_token=self.hub_bearer,
            )
            self.assertFalse(err, res)

        # REST /mint-key endpoint works with X-Admin-Key
        code, _h, body = _http_json(
            "POST",
            f"{self.hub.url}/mint-key",
            {"device": "device-b", "ttl_seconds": 300},
            headers={"X-Admin-Key": self.admin_key},
        )
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(body["device"], "device-b")
        self.assertTrue(body["device_key"].startswith("dmk_"))

    def test_08_mcp_http_upstream_proxy(self) -> None:
        # Wrong device key cannot reach upstream proxy
        err, bad = _mcp_call(
            self.hub.url,
            "hub_read_file",
            {"device": "bridge-c", "device_key": self.key_a, "path": "README.md"},
            bearer_token=self.hub_bearer,
        )
        self.assertTrue(err)
        self.assertEqual(bad["error"], "device_key_mismatch")
        self.assertEqual(len(self.upstream.received_calls), 0)

        # Correct device key proxies cleanly and strips device / device_key
        err, proxied = _mcp_call(
            self.hub.url,
            "hub_read_file",
            {"device": "bridge-c", "device_key": self.key_proxy, "path": "README.md"},
            bearer_token=self.hub_bearer,
        )
        self.assertFalse(err, proxied)
        self.assertTrue(proxied["proxied"])
        self.assertEqual(proxied["upstream_tool"], "read_file")
        self.assertEqual(proxied["upstream_args"], {"path": "README.md"})

    def test_09_stdio_mcp_roundtrip(self) -> None:
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "hub_list_devices", "arguments": {}}},
        ]
        stdin_data = "\n".join(json.dumps(r) for r in requests) + "\n"
        proc = subprocess.run(
            [sys.executable, str(ROOT / "hubctl"), "serve-stdio", "--trusted"],
            input=stdin_data,
            capture_output=True,
            text=True,
            check=True,
            timeout=15,
        )
        lines = [json.loads(line) for line in proc.stdout.strip().splitlines() if line.strip()]
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[0]["result"]["serverInfo"]["name"], "swarm-hub-mcp")
        tool_names = [t["name"] for t in lines[1]["result"]["tools"]]
        self.assertIn("hub_list_devices", tool_names)
        self.assertIn("hub_mint_device_key", tool_names)
        self.assertIn("hub_read_file", tool_names)
        self.assertFalse(lines[2]["result"]["isError"])


if __name__ == "__main__":
    unittest.main()
