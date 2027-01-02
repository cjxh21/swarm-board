"""E2E tests for Hub v2 features: pull-mode NAT traversal, instant unregister/DELETE, and OAuth 2.1 + PKCE S256."""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import stat
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from swarm_hub.http_server import MAX_BODY_BYTES, HubHttpServer
from swarm_hub.node import DeviceNodeServer
from swarm_hub.oauth import OAuthProvider
from swarm_hub.registry import DeviceRegistry


def _http_json(
    method: str,
    url: str,
    payload: dict | None = None,
    *,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict, dict[str, str]]:
    hdrs = dict(headers or {})
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, (json.loads(raw) if raw else {}), dict(resp.headers.items())
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        try:
            body = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            body = {"raw": raw}
        return exc.code, body, dict(exc.headers.items())


def _mcp_call(hub_url: str, tool: str, arguments: dict, *, bearer: str | None = None) -> tuple[int, dict]:
    headers = {"Accept": "application/json"}
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    status, body, _ = _http_json(
        "POST",
        f"{hub_url}/mcp",
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}},
        headers=headers,
    )
    return status, body


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class TestHubV2E2E(unittest.TestCase):
    def test_pull_mode_outbound_node_and_instant_unregister(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_a, tempfile.TemporaryDirectory() as tmp_b:
            Path(tmp_a, "hello.txt").write_text("from-pull-node-a", encoding="utf-8")
            Path(tmp_b, "secret.txt").write_text("from-pull-node-b", encoding="utf-8")

            reg = DeviceRegistry(admin_key="adm_secret_123")
            hub = HubHttpServer(reg, host="127.0.0.1", port=0)
            hub.start_background()

            node_a = DeviceNodeServer(
                device_id="pull-a",
                roots=[tmp_a],
                mode="pull",
                hub_url=hub.url,
                device_key="key_pull_a",
                poll_timeout=1.0,
            )
            node_b = DeviceNodeServer(
                device_id="pull-b",
                roots=[tmp_b],
                mode="pull",
                hub_url=hub.url,
                device_key="key_pull_b",
                poll_timeout=1.0,
            )
            node_a.start_background()
            node_b.start_background()
            try:
                self.assertEqual(node_a.actual_port, 0)
                self.assertEqual(node_a.url, "")

                status, listed = _mcp_call(hub.url, "hub_list_devices", {})
                self.assertEqual(status, 200)
                text = listed["result"]["content"][0]["text"]
                parsed = json.loads(text)
                by_id = {d["device"]: d for d in parsed["devices"]}
                self.assertEqual(by_id["pull-a"]["transport"], "pull")
                self.assertEqual(by_id["pull-b"]["transport"], "pull")
                self.assertNotIn("key_pull_a", text)

                # Real file read through outbound pull queue
                _, read_resp = _mcp_call(
                    hub.url,
                    "hub_read_file",
                    {"device": "pull-a", "device_key": "key_pull_a", "path": "hello.txt"},
                )
                self.assertFalse(read_resp["result"]["isError"], read_resp)
                self.assertIn("from-pull-node-a", read_resp["result"]["content"][0]["text"])

                # Cross-device key mismatch still strictly rejected
                _, bad_resp = _mcp_call(
                    hub.url,
                    "hub_read_file",
                    {"device": "pull-b", "device_key": "key_pull_a", "path": "secret.txt"},
                )
                self.assertTrue(bad_resp["result"]["isError"])
                self.assertIn("device_key_mismatch", bad_resp["result"]["content"][0]["text"])

                # Instant graceful unregister on node stop (0s wait vs 60s TTL)
                node_a.stop()
                _, after_stop = _mcp_call(hub.url, "hub_list_devices", {})
                after_ids = [d["device"] for d in json.loads(after_stop["result"]["content"][0]["text"])["devices"]]
                self.assertNotIn("pull-a", after_ids)
                self.assertIn("pull-b", after_ids)

                _, call_gone = _mcp_call(
                    hub.url,
                    "hub_read_file",
                    {"device": "pull-a", "device_key": "key_pull_a", "path": "hello.txt"},
                )
                self.assertTrue(call_gone["result"]["isError"])
                self.assertIn("device_not_found", call_gone["result"]["content"][0]["text"])

                # Admin DELETE /devices/pull-b
                del_bad, _, _ = _http_json("DELETE", f"{hub.url}/devices/pull-b", headers={"X-Admin-Key": "wrong"})
                self.assertEqual(del_bad, 403)
                del_ok, del_body, _ = _http_json("DELETE", f"{hub.url}/devices/pull-b", headers={"X-Admin-Key": "adm_secret_123"})
                self.assertEqual(del_ok, 200)
                self.assertEqual(del_body["status"], "removed")
            finally:
                node_a.stop()
                node_b.stop()
                hub.stop()

    def test_oauth21_pkce_s256_full_flow(self) -> None:
        reg = DeviceRegistry(
            admin_key="adm_oauth_pw",
            oauth_enabled=True,
            oauth_issuer="",
            oauth_passphrase="adm_oauth_pw",
        )
        hub = HubHttpServer(reg, host="127.0.0.1", port=0)
        hub.start_background()
        try:
            # 1. Discovery metadata
            st1, as_meta, _ = _http_json("GET", f"{hub.url}/.well-known/oauth-authorization-server")
            self.assertEqual(st1, 200)
            self.assertIn("S256", as_meta["code_challenge_methods_supported"])
            self.assertIn("client_secret_post", as_meta["token_endpoint_auth_methods_supported"])
            self.assertIn("client_secret_basic", as_meta["token_endpoint_auth_methods_supported"])
            self.assertTrue(as_meta["revocation_endpoint"].endswith("/oauth/revoke"))
            self.assertEqual(
                as_meta["revocation_endpoint_auth_methods_supported"],
                ["client_secret_post", "client_secret_basic"],
            )

            st2, pr_meta, _ = _http_json("GET", f"{hub.url}/.well-known/oauth-protected-resource")
            self.assertEqual(st2, 200)
            self.assertTrue(pr_meta["resource"].endswith("/mcp"))

            st2_mcp, pr_meta_mcp, _ = _http_json("GET", f"{hub.url}/.well-known/oauth-protected-resource/mcp")
            self.assertEqual(st2_mcp, 200)
            self.assertEqual(pr_meta_mcp, pr_meta)

            # 1b. HEAD returns 405
            conn_head = http.client.HTTPConnection("127.0.0.1", hub.actual_port, timeout=10)
            try:
                conn_head.request("HEAD", "/mcp")
                resp_head = conn_head.getresponse()
                resp_head.read()
                self.assertEqual(resp_head.status, 405)
            finally:
                conn_head.close()

            # 2. Unauthenticated /mcp returns 401 with RFC9728 WWW-Authenticate & Connection: close
            st_unauth, _, unauth_hdrs = _http_json(
                "POST",
                f"{hub.url}/mcp",
                {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            )
            self.assertEqual(st_unauth, 401)
            www_auth = unauth_hdrs.get("WWW-Authenticate", "")
            self.assertIn('error="invalid_token"', www_auth)
            self.assertIn('error_description="Authentication required"', www_auth)
            self.assertIn("/.well-known/oauth-protected-resource/mcp", www_auth)
            self.assertEqual(unauth_hdrs.get("Connection", "").lower(), "close")

            # 3. Dynamic Client Registration (default client_secret_post + secret fields)
            st_reg, client, _ = _http_json(
                "POST",
                f"{hub.url}/oauth/register",
                {"client_name": "gemini-test", "redirect_uris": ["https://client.example/cb"]},
            )
            self.assertEqual(st_reg, 201)
            client_id = client["client_id"]
            self.assertEqual(client["token_endpoint_auth_method"], "client_secret_post")
            self.assertTrue(client["client_secret"].startswith("hub_cs_"))
            self.assertIsInstance(client["client_id_issued_at"], int)
            self.assertGreater(client["client_id_issued_at"], 0)
            self.assertEqual(client["client_secret_expires_at"], 0)
            self.assertEqual(client["scope"], "mcp")

            # DCR with client_secret_basic also issues secret; none omits secret
            st_basic, basic_client, _ = _http_json(
                "POST",
                f"{hub.url}/oauth/register",
                {
                    "client_name": "basic-test",
                    "redirect_uris": ["https://client.example/cb"],
                    "token_endpoint_auth_method": "client_secret_basic",
                },
            )
            self.assertEqual(st_basic, 201)
            self.assertEqual(basic_client["token_endpoint_auth_method"], "client_secret_basic")
            self.assertTrue(basic_client["client_secret"].startswith("hub_cs_"))

            st_none, none_client, _ = _http_json(
                "POST",
                f"{hub.url}/oauth/register",
                {
                    "client_name": "public-test",
                    "redirect_uris": ["https://client.example/cb"],
                    "token_endpoint_auth_method": "none",
                },
            )
            self.assertEqual(st_none, 201)
            self.assertEqual(none_client["token_endpoint_auth_method"], "none")
            self.assertNotIn("client_secret", none_client)

            # 4. PKCE S256 Authorize (wrong pw rejected, right pw returns 302 with code)
            verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")

            bad_form = urllib.parse.urlencode(
                {
                    "client_id": client_id,
                    "redirect_uri": "https://client.example/cb",
                    "state": "xyz",
                    "scope": "mcp",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "passphrase": "wrong",
                }
            ).encode("utf-8")
            opener = urllib.request.build_opener(_NoRedirect)
            req_bad = urllib.request.Request(
                f"{hub.url}/oauth/authorize",
                data=bad_form,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                opener.open(req_bad, timeout=10)
            self.assertEqual(ctx.exception.code, 403)

            ok_form = urllib.parse.urlencode(
                {
                    "client_id": client_id,
                    "redirect_uri": "https://client.example/cb",
                    "state": "xyz",
                    "scope": "mcp",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "passphrase": "adm_oauth_pw",
                }
            ).encode("utf-8")
            req_ok = urllib.request.Request(
                f"{hub.url}/oauth/authorize",
                data=ok_form,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx2:
                opener.open(req_ok, timeout=10)
            self.assertEqual(ctx2.exception.code, 302)
            location = ctx2.exception.headers.get("Location", "")
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(location).query)
            self.assertEqual(qs["state"][0], "xyz")
            code = qs["code"][0]

            # 5. Token exchange (wrong PKCE verifier fails)
            client_secret = client["client_secret"]
            st_bad_secret, _, _ = _http_json(
                "POST",
                f"{hub.url}/oauth/token",
                {
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": "https://client.example/cb",
                    "code_verifier": verifier,
                    "client_id": client_id,
                    "client_secret": "wrong_secret",
                },
            )
            self.assertEqual(st_bad_secret, 401)

            st_bad_tok, _, _ = _http_json(
                "POST",
                f"{hub.url}/oauth/token",
                {
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": "https://client.example/cb",
                    "code_verifier": "wrong_verifier",
                    "client_id": client_id,
                    "client_secret": client_secret,
                },
            )
            self.assertEqual(st_bad_tok, 400)

            # Re-authorize for valid code exchange
            with self.assertRaises(urllib.error.HTTPError) as ctx3:
                opener.open(req_ok, timeout=10)
            code2 = urllib.parse.parse_qs(urllib.parse.urlparse(ctx3.exception.headers["Location"]).query)["code"][0]

            st_tok, tok, _ = _http_json(
                "POST",
                f"{hub.url}/oauth/token",
                {
                    "grant_type": "authorization_code",
                    "code": code2,
                    "redirect_uri": "https://client.example/cb",
                    "code_verifier": verifier,
                    "client_id": client_id,
                    "client_secret": client_secret,
                },
            )
            self.assertEqual(st_tok, 200)
            access_token = tok["access_token"]
            refresh_token = tok["refresh_token"]

            # 6. Call /mcp using OAuth Bearer access token
            st_mcp, mcp_resp = _mcp_call(hub.url, "hub_list_devices", {}, bearer=access_token)
            self.assertEqual(st_mcp, 200)
            self.assertIn("devices", mcp_resp["result"]["content"][0]["text"])

            # 7. Refresh token rotation
            st_ref, ref_tok, _ = _http_json(
                "POST",
                f"{hub.url}/oauth/token",
                {
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": client_id,
                    "client_secret": client_secret,
                },
            )
            self.assertEqual(st_ref, 200)
            self.assertNotEqual(ref_tok["access_token"], access_token)
            st_mcp2, _ = _mcp_call(hub.url, "hub_list_devices", {}, bearer=ref_tok["access_token"])
            self.assertEqual(st_mcp2, 200)

            # 8. Revocation endpoint returns 200 and truly revokes access & refresh tokens
            st_rev, rev_body, _ = _http_json("POST", f"{hub.url}/oauth/revoke", {"token": ref_tok["access_token"]})
            self.assertEqual(st_rev, 200)
            self.assertTrue(rev_body.get("ok"))
            st_after_rev, _ = _mcp_call(hub.url, "hub_list_devices", {}, bearer=ref_tok["access_token"])
            self.assertEqual(st_after_rev, 401)
            st_ref_after_rev, _, _ = _http_json(
                "POST",
                f"{hub.url}/oauth/token",
                {
                    "grant_type": "refresh_token",
                    "refresh_token": ref_tok["refresh_token"],
                    "client_id": client_id,
                    "client_secret": client_secret,
                },
            )
            self.assertEqual(st_ref_after_rev, 400)
        finally:
            hub.stop()

    def test_oauth_401_drains_body_then_immediate_register(self) -> None:
        reg = DeviceRegistry(
            admin_key="adm_oauth_pw",
            oauth_enabled=True,
            oauth_issuer="",
            oauth_passphrase="adm_oauth_pw",
        )
        hub = HubHttpServer(reg, host="127.0.0.1", port=0)
        hub.start_background()
        conn = http.client.HTTPConnection("127.0.0.1", hub.actual_port, timeout=10)
        try:
            mcp_body = json.dumps(
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}}
            ).encode("utf-8")
            conn.request(
                "POST",
                "/mcp",
                body=mcp_body,
                headers={"Content-Type": "application/json", "Connection": "keep-alive"},
            )
            r1 = conn.getresponse()
            r1.read()
            self.assertEqual(r1.status, 401)
            self.assertEqual((r1.getheader("Connection") or "").lower(), "close")
            self.assertIn("/.well-known/oauth-protected-resource/mcp", r1.getheader("WWW-Authenticate") or "")

            # Immediately POST /oauth/register on the same HTTPConnection object
            reg_body = json.dumps(
                {"client_name": "keepalive-regression", "redirect_uris": ["https://client.example/cb"]}
            ).encode("utf-8")
            conn.request("POST", "/oauth/register", body=reg_body, headers={"Content-Type": "application/json"})
            r2 = conn.getresponse()
            data = json.loads(r2.read().decode("utf-8"))
            self.assertEqual(r2.status, 201)
            self.assertIn("client_id", data)
            self.assertIn("client_secret", data)
            self.assertIn("client_id_issued_at", data)
            self.assertEqual(data.get("client_secret_expires_at"), 0)
        finally:
            conn.close()
            hub.stop()

    def test_node_hub_post_sets_user_agent(self) -> None:
        captured: dict[str, str] = {}

        class CaptureHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0") or 0)
                if length > 0:
                    self.rfile.read(length)
                captured["user_agent"] = self.headers.get("User-Agent", "")
                raw = json.dumps({"ok": True}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        server = ThreadingHTTPServer(("127.0.0.1", 0), CaptureHandler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmp_dir:
                node = DeviceNodeServer(
                    device_id="ua-test",
                    roots=[tmp_dir],
                    mode="pull",
                    hub_url=f"http://127.0.0.1:{port}",
                )
                ok, code, _ = node._hub_post("/register", {"device": "ua-test"}, timeout=5.0)
                self.assertTrue(ok)
                self.assertEqual(code, 200)
                self.assertEqual(captured.get("user_agent"), "swarm-hub-node/0.5")
        finally:
            server.shutdown()
            server.server_close()

    def test_oauth_admin_session_omits_keys_and_rejects_wrong_device_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            reg = DeviceRegistry(
                admin_key="adm_oauth_secret_xyz",
                bearer_token="static_bearer_only",
                oauth_enabled=True,
                oauth_issuer="",
                oauth_passphrase="adm_oauth_secret_xyz",
            )
            hub = HubHttpServer(reg, host="127.0.0.1", port=0)
            hub.start_background()
            node = DeviceNodeServer(
                device_id="oauth-node",
                roots=[tmp_dir],
                mode="pull",
                hub_url=hub.url,
                device_key="dev_key_oauth_node",
                poll_timeout=1.0,
            )
            node.start_background()
            try:
                # Complete OAuth 2.1 PKCE S256 login flow
                st_reg, client, _ = _http_json(
                    "POST",
                    f"{hub.url}/oauth/register",
                    {"client_name": "oauth-admin-test", "redirect_uris": ["https://client.example/cb"]},
                )
                self.assertEqual(st_reg, 201)
                verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
                challenge = (
                    base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
                    .rstrip(b"=")
                    .decode("ascii")
                )
                form = urllib.parse.urlencode(
                    {
                        "client_id": client["client_id"],
                        "redirect_uri": "https://client.example/cb",
                        "state": "s1",
                        "scope": "mcp",
                        "code_challenge": challenge,
                        "code_challenge_method": "S256",
                        "passphrase": "adm_oauth_secret_xyz",
                    }
                ).encode("utf-8")
                opener = urllib.request.build_opener(_NoRedirect)
                req = urllib.request.Request(
                    f"{hub.url}/oauth/authorize",
                    data=form,
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    opener.open(req, timeout=10)
                self.assertEqual(ctx.exception.code, 302)
                code = urllib.parse.parse_qs(urllib.parse.urlparse(ctx.exception.headers["Location"]).query)["code"][0]

                st_tok, tok, _ = _http_json(
                    "POST",
                    f"{hub.url}/oauth/token",
                    {
                        "grant_type": "authorization_code",
                        "code": code,
                        "redirect_uri": "https://client.example/cb",
                        "code_verifier": verifier,
                        "client_id": client["client_id"],
                        "client_secret": client["client_secret"],
                    },
                )
                self.assertEqual(st_tok, 200)
                access_token = tok["access_token"]

                # 1. OAuth token can call hub_run_command without device_key
                st_cmd, cmd_resp = _mcp_call(
                    hub.url,
                    "hub_run_command",
                    {"device": "oauth-node", "command": "echo oauth-admin-ok"},
                    bearer=access_token,
                )
                self.assertEqual(st_cmd, 200)
                self.assertFalse(cmd_resp["result"]["isError"], cmd_resp)
                cmd_text = cmd_resp["result"]["content"][0]["text"]
                self.assertIn("oauth-admin-ok", cmd_text)
                self.assertNotIn("adm_oauth_secret_xyz", cmd_text)

                # 2. OAuth token can call hub_mint_device_key without admin_key
                st_mint, mint_resp = _mcp_call(
                    hub.url,
                    "hub_mint_device_key",
                    {"device": "oauth-node", "ttl_seconds": 60, "label": "test"},
                    bearer=access_token,
                )
                self.assertEqual(st_mint, 200)
                self.assertFalse(mint_resp["result"]["isError"], mint_resp)
                mint_text = mint_resp["result"]["content"][0]["text"]
                self.assertIn("device_key", mint_text)
                self.assertNotIn("adm_oauth_secret_xyz", mint_text)

                # 3. OAuth token with explicit wrong device_key is strictly rejected
                st_bad, bad_resp = _mcp_call(
                    hub.url,
                    "hub_run_command",
                    {"device": "oauth-node", "device_key": "wrong_key", "command": "echo nope"},
                    bearer=access_token,
                )
                self.assertEqual(st_bad, 200)
                self.assertTrue(bad_resp["result"]["isError"])
                self.assertIn("device_key_mismatch", bad_resp["result"]["content"][0]["text"])

                # 4. Static bearer_token does NOT auto-elevate to trusted_admin
                st_static, static_resp = _mcp_call(
                    hub.url,
                    "hub_run_command",
                    {"device": "oauth-node", "command": "echo nope"},
                    bearer="static_bearer_only",
                )
                self.assertEqual(st_static, 200)
                self.assertTrue(static_resp["result"]["isError"])
                self.assertIn("device_key_required", static_resp["result"]["content"][0]["text"])

                # 5. OAuth dev mode (empty passphrase) does NOT elevate to trusted_admin
                hub.oauth.passphrase = None
                st_dev, dev_resp = _mcp_call(
                    hub.url,
                    "hub_run_command",
                    {"device": "oauth-node", "command": "echo nope"},
                    bearer=access_token,
                )
                self.assertEqual(st_dev, 200)
                self.assertTrue(dev_resp["result"]["isError"])
                self.assertIn("device_key_required", dev_resp["result"]["content"][0]["text"])
            finally:
                node.stop()
                hub.stop()

    def test_oauth_state_path_persistence_across_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            state_path = Path(tmp_dir) / "oauth_state.json"
            p1 = OAuthProvider(enabled=True, passphrase="pw_persist", state_path=state_path)
            st_reg, client = p1.register_client(
                {"client_name": "persist-client", "redirect_uris": ["https://client.example/cb"]}
            )
            self.assertEqual(st_reg, 201)
            client_id = client["client_id"]

            verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
            challenge = (
                base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
                .rstrip(b"=")
                .decode("ascii")
            )
            ok, redirect_url = p1.approve_authorization(
                {
                    "client_id": client_id,
                    "redirect_uri": "https://client.example/cb",
                    "state": "p1",
                    "scope": "mcp",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "passphrase": "pw_persist",
                }
            )
            self.assertTrue(ok)
            code = urllib.parse.parse_qs(urllib.parse.urlparse(redirect_url).query)["code"][0]
            st_tok, tok = p1.exchange_token(
                {
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": "https://client.example/cb",
                    "code_verifier": verifier,
                    "client_id": client_id,
                    "client_secret": client["client_secret"],
                }
            )
            self.assertEqual(st_tok, 200)
            access_token = tok["access_token"]
            refresh_token = tok["refresh_token"]

            # Simulate restart with a new OAuthProvider instance pointing to the same state_path
            p2 = OAuthProvider(enabled=True, passphrase="pw_persist", state_path=state_path)
            self.assertIn(client_id, p2._clients)
            self.assertTrue(p2.is_valid_access_token(access_token))

            st_ref, ref_tok = p2.exchange_token(
                {
                    "grant_type": "refresh_token",
                    "refresh_token": refresh_token,
                    "client_id": client_id,
                    "client_secret": client["client_secret"],
                }
            )
            self.assertEqual(st_ref, 200)
            self.assertNotEqual(ref_tok["access_token"], access_token)
            self.assertTrue(p2.is_valid_access_token(ref_tok["access_token"]))

    def test_http_content_length_validation_and_401_drain_limit(self) -> None:
        reg = DeviceRegistry(
            admin_key="adm_secret_cl",
            oauth_enabled=True,
            oauth_passphrase="adm_secret_cl",
        )
        hub = HubHttpServer(reg, host="127.0.0.1", port=0)
        hub.start_background()
        try:
            # Non-numeric Content-Length -> 400
            conn = http.client.HTTPConnection("127.0.0.1", hub.actual_port, timeout=10)
            try:
                conn.putrequest("POST", "/register")
                conn.putheader("Content-Type", "application/json")
                conn.putheader("Content-Length", "not-a-number")
                conn.endheaders()
                resp = conn.getresponse()
                body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(resp.status, 400)
                self.assertEqual(body.get("error"), "invalid_content_length")
            finally:
                conn.close()

            # Negative Content-Length -> 400
            conn = http.client.HTTPConnection("127.0.0.1", hub.actual_port, timeout=10)
            try:
                conn.putrequest("POST", "/register")
                conn.putheader("Content-Type", "application/json")
                conn.putheader("Content-Length", "-5")
                conn.endheaders()
                resp = conn.getresponse()
                body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(resp.status, 400)
                self.assertEqual(body.get("error"), "invalid_content_length")
            finally:
                conn.close()

            # Oversized Content-Length -> 413 without reading body
            conn = http.client.HTTPConnection("127.0.0.1", hub.actual_port, timeout=10)
            try:
                conn.putrequest("POST", "/register")
                conn.putheader("Content-Type", "application/json")
                conn.putheader("Content-Length", str(MAX_BODY_BYTES + 1))
                conn.endheaders()
                resp = conn.getresponse()
                body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(resp.status, 413)
                self.assertEqual(body.get("error"), "payload_too_large")
                self.assertEqual((resp.getheader("Connection") or "").lower(), "close")
            finally:
                conn.close()

            # 401 body drain is also bounded by MAX_BODY_BYTES -> 401 + Connection: close
            conn = http.client.HTTPConnection("127.0.0.1", hub.actual_port, timeout=10)
            try:
                conn.putrequest("POST", "/mcp")
                conn.putheader("Content-Type", "application/json")
                conn.putheader("Content-Length", str(MAX_BODY_BYTES + 1024))
                conn.endheaders()
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 401)
                self.assertEqual((resp.getheader("Connection") or "").lower(), "close")
            finally:
                conn.close()
        finally:
            hub.stop()

    def test_poll_timeout_and_mint_key_ttl_validation(self) -> None:
        reg = DeviceRegistry(admin_key="adm_param_test")
        ok_reg, code_reg, resp_reg = reg.register_node(
            {"device": "dev-p", "transport": "pull"}, auth_token="adm_param_test"
        )
        self.assertTrue(ok_reg, f"register_node failed: {code_reg} {resp_reg}")
        hub = HubHttpServer(reg, host="127.0.0.1", port=0)
        hub.start_background()
        try:
            for bad_timeout in ["abc", True, "nan", "inf"]:
                st, body, _ = _http_json(
                    "POST",
                    f"{hub.url}/rpc/poll",
                    {"device": "dev-p", "timeout_seconds": bad_timeout},
                    headers={"X-Device-Key": "adm_param_test"},
                )
                self.assertEqual(st, 400, f"expected 400 for timeout_seconds={bad_timeout!r}, got {st}: {body}")
                self.assertEqual(body.get("error"), "invalid_timeout_seconds")

            for bad_ttl in ["not-an-int", True, None]:
                st, body, _ = _http_json(
                    "POST",
                    f"{hub.url}/mint-key",
                    {"device": "dev-p", "ttl_seconds": bad_ttl},
                    headers={"X-Admin-Key": "adm_param_test"},
                )
                self.assertEqual(st, 400, f"expected 400 for ttl_seconds={bad_ttl!r}, got {st}: {body}")
                self.assertEqual(body.get("error"), "invalid_ttl_seconds")
        finally:
            hub.stop()

    def test_oauth_basic_auth_unknown_client_pkce_required_and_revoke_persistence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            state_path = Path(tmp_dir) / "oauth_state.json"
            reg = DeviceRegistry(
                admin_key="adm_basic_pw",
                oauth_enabled=True,
                oauth_passphrase="adm_basic_pw",
            )
            hub = HubHttpServer(reg, host="127.0.0.1", port=0)
            hub.oauth.state_path = state_path
            hub.start_background()
            try:
                # Register a client using client_secret_basic
                st_reg, client = hub.oauth.register_client(
                    {
                        "client_name": "basic-auth-client",
                        "redirect_uris": ["https://client.example/cb"],
                        "token_endpoint_auth_method": "client_secret_basic",
                    }
                )
                self.assertEqual(st_reg, 201)
                cid = client["client_id"]
                csecret = client["client_secret"]

                verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
                challenge = (
                    base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
                    .rstrip(b"=")
                    .decode("ascii")
                )

                # Unknown client_id rejected
                ok_unk, err_unk = hub.oauth.approve_authorization(
                    {
                        "client_id": "hub_client_unknown",
                        "redirect_uri": "https://client.example/cb",
                        "code_challenge": challenge,
                        "code_challenge_method": "S256",
                        "passphrase": "adm_basic_pw",
                    }
                )
                self.assertFalse(ok_unk)
                self.assertIn("Unknown", err_unk)

                # Empty code_challenge rejected
                ok_pkce, err_pkce = hub.oauth.approve_authorization(
                    {
                        "client_id": cid,
                        "redirect_uri": "https://client.example/cb",
                        "code_challenge": "",
                        "code_challenge_method": "S256",
                        "passphrase": "adm_basic_pw",
                    }
                )
                self.assertFalse(ok_pkce)
                self.assertIn("code_challenge", err_pkce)

                # Valid authorize
                ok_auth, redirect_url = hub.oauth.approve_authorization(
                    {
                        "client_id": cid,
                        "redirect_uri": "https://client.example/cb",
                        "code_challenge": challenge,
                        "code_challenge_method": "S256",
                        "passphrase": "adm_basic_pw",
                    }
                )
                self.assertTrue(ok_auth)
                code = urllib.parse.parse_qs(urllib.parse.urlparse(redirect_url).query)["code"][0]

                # Missing secret fails with 401
                st_no_auth, _, _ = _http_json(
                    "POST",
                    f"{hub.url}/oauth/token",
                    {
                        "grant_type": "authorization_code",
                        "code": code,
                        "redirect_uri": "https://client.example/cb",
                        "code_verifier": verifier,
                    },
                )
                self.assertEqual(st_no_auth, 401)

                # Valid Basic auth succeeds (code was not burned by failed auth)
                basic = base64.b64encode(f"{cid}:{csecret}".encode("utf-8")).decode("ascii")
                st_ok, tok, _ = _http_json(
                    "POST",
                    f"{hub.url}/oauth/token",
                    {
                        "grant_type": "authorization_code",
                        "code": code,
                        "redirect_uri": "https://client.example/cb",
                        "code_verifier": verifier,
                    },
                    headers={"Authorization": f"Basic {basic}"},
                )
                self.assertEqual(st_ok, 200)
                at = tok["access_token"]
                rt = tok["refresh_token"]

                # Revoking refresh_token also revokes access_token and persists
                st_rev, rev_body, _ = _http_json("POST", f"{hub.url}/oauth/revoke", {"token": rt})
                self.assertEqual(st_rev, 200)
                self.assertTrue(rev_body.get("ok"))

                reloaded = OAuthProvider(enabled=True, passphrase="adm_basic_pw", state_path=state_path)
                self.assertFalse(reloaded.is_valid_access_token(at))
            finally:
                hub.stop()

    def test_oauth_save_state_concurrent_atomic_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            state_path = Path(tmp_dir) / "oauth_state.json"
            provider = OAuthProvider(enabled=True, passphrase="pw_conc", state_path=state_path)
            errors: list[Exception] = []

            def worker(idx: int) -> None:
                try:
                    for j in range(10):
                        provider.register_client(
                            {
                                "client_name": f"c-{idx}-{j}",
                                "redirect_uris": ["https://client.example/cb"],
                            }
                        )
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=15)

            self.assertEqual(errors, [])
            self.assertTrue(state_path.exists())
            mode = stat.S_IMODE(os.stat(state_path).st_mode)
            self.assertEqual(mode, 0o600)
            leftovers = [p.name for p in Path(tmp_dir).iterdir() if p.name.endswith(".tmp")]
            self.assertEqual(leftovers, [])
            parsed = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertEqual(len(parsed["clients"]), 60)


if __name__ == "__main__":
    unittest.main()
