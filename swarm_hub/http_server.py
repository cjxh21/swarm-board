"""Streamable HTTP MCP server for `hubctl serve-http` (/mcp, /health, /register, /unregister, /devices/<id>, /rpc/*, /oauth/*, /mint-key)."""

from __future__ import annotations

import base64
import json
import math
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from . import __version__
from .mcp_server import HubMcpServer
from .oauth import OAuthProvider
from .registry import DeviceRegistry
from .security import constant_time_eq

MAX_BODY_BYTES = 4 * 1024 * 1024
STATIC_DIR = Path(__file__).resolve().parent / "static"


def _read_static(filename: str) -> bytes | None:
    try:
        return (STATIC_DIR / filename).read_bytes()
    except OSError:
        return None


class _InvalidContentLength(ValueError):
    pass


class _BodyTooLarge(ValueError):
    pass


def _extract_bearer(headers: Any) -> str | None:
    auth = headers.get("Authorization") or headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip() or None
    return None


def _extract_basic_auth(headers: Any) -> tuple[str, str] | None:
    auth = headers.get("Authorization") or headers.get("authorization") or ""
    if not auth.lower().startswith("basic "):
        return None
    token = auth[6:].strip()
    if not token:
        return None
    try:
        decoded = base64.b64decode(token, validate=True).decode("utf-8")
    except Exception:  # noqa: BLE001
        return ("", "")
    if ":" not in decoded:
        return ("", "")
    cid, secret = decoded.split(":", 1)
    return (unquote(cid), unquote(secret))


class HubHttpServer:
    """Zero-dependency Streamable HTTP MCP Hub server with optional OAuth 2.1 & NAT-friendly pull RPC."""

    def __init__(
        self,
        registry: DeviceRegistry,
        *,
        host: str = "127.0.0.1",
        port: int = 8765,
        oauth_enabled: bool | None = None,
        oauth_issuer: str | None = None,
        oauth_passphrase: str | None = None,
    ) -> None:
        self.registry = registry
        self.mcp = HubMcpServer(registry)
        self.host = host
        self.port = int(port)
        self.oauth = OAuthProvider(
            enabled=registry.oauth_enabled if oauth_enabled is None else bool(oauth_enabled),
            issuer=(oauth_issuer if oauth_issuer is not None else registry.oauth_issuer),
            passphrase=(oauth_passphrase if oauth_passphrase is not None else registry.oauth_passphrase),
        )
        self._sessions: set[str] = set()
        self._lock = threading.Lock()
        self._server = self._build_server()
        self.actual_port = self._server.server_address[1]

    @property
    def url(self) -> str:
        display_host = "127.0.0.1" if self.host in {"0.0.0.0", "::"} else self.host
        return f"http://{display_host}:{self.actual_port}"

    def _build_server(self) -> ThreadingHTTPServer:
        hub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _base_url(self) -> str:
                host_hdr = self.headers.get("Host") or f"127.0.0.1:{hub.actual_port}"
                proto = self.headers.get("X-Forwarded-Proto") or "http"
                return f"{proto}://{host_hdr}"

            def _cors_headers(self) -> None:
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
                self.send_header(
                    "Access-Control-Allow-Headers",
                    "Content-Type, Authorization, Accept, Mcp-Session-Id, X-Admin-Key, X-Device-Key",
                )
                self.send_header("Access-Control-Expose-Headers", "Mcp-Session-Id")

            def _send_json(
                self,
                code: int,
                payload: Any,
                *,
                extra_headers: dict[str, str] | None = None,
            ) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self._cors_headers()
                if extra_headers:
                    for k, v in extra_headers.items():
                        self.send_header(k, v)
                self.end_headers()
                self.wfile.write(raw)

            def _send_html(self, code: int, html_body: str) -> None:
                raw = html_body.encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _send_static_asset(self, filename: str, content_type: str, *, head_only: bool = False) -> None:
                raw = _read_static(filename)
                if raw is None:
                    if head_only:
                        self._send_empty(404)
                    else:
                        self._send_json(404, {"ok": False, "error": "not_found"})
                    return
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "public, max-age=300")
                self.send_header("Cross-Origin-Resource-Policy", "cross-origin")
                self._cors_headers()
                self.end_headers()
                if not head_only:
                    self.wfile.write(raw)

            def _send_empty(self, code: int, *, extra_headers: dict[str, str] | None = None) -> None:
                self.send_response(code)
                self.send_header("Content-Length", "0")
                self._cors_headers()
                if extra_headers:
                    for k, v in extra_headers.items():
                        self.send_header(k, v)
                self.end_headers()

            def _read_body(self) -> str:
                raw_len = self.headers.get("Content-Length", "0")
                try:
                    length = int(raw_len or 0)
                except (TypeError, ValueError) as exc:
                    raise _InvalidContentLength("Invalid Content-Length header") from exc
                if length < 0:
                    raise _InvalidContentLength("Negative Content-Length header")
                if length > MAX_BODY_BYTES:
                    raise _BodyTooLarge(f"Request body exceeds limit of {MAX_BODY_BYTES} bytes")
                if length == 0:
                    return ""
                return self.rfile.read(length).decode("utf-8", errors="replace")

            def _read_json(self) -> tuple[bool, Any]:
                body = self._read_body()
                if not body:
                    return True, {}
                try:
                    return True, json.loads(body)
                except json.JSONDecodeError as exc:
                    return False, str(exc)

            def _read_form_or_json(self) -> dict[str, str]:
                ctype = (self.headers.get("Content-Type") or "").lower()
                raw = self._read_body()
                if not raw:
                    return {}
                if "application/json" in ctype:
                    try:
                        parsed = json.loads(raw)
                        return {str(k): str(v) for k, v in parsed.items()} if isinstance(parsed, dict) else {}
                    except json.JSONDecodeError:
                        return {}
                qs = parse_qs(raw, keep_blank_values=True)
                return {k: v[0] for k, v in qs.items() if v}

            def _check_mcp_bearer(self) -> tuple[bool, bool]:
                expected = hub.registry.bearer_token
                oauth_on = hub.oauth.enabled
                if not expected and not oauth_on:
                    return True, False
                provided = _extract_bearer(self.headers)
                if expected and constant_time_eq(provided, expected):
                    return True, False
                if oauth_on and hub.oauth.is_valid_access_token(provided):
                    return True, bool(hub.oauth.passphrase)
                extra_headers: dict[str, str] = {}
                if oauth_on:
                    iss = hub.oauth._effective_issuer(self._base_url())
                    extra_headers["WWW-Authenticate"] = (
                        f'Bearer error="invalid_token", error_description="Authentication required", resource_metadata="{iss}/.well-known/oauth-protected-resource/mcp"'
                    )
                # Drain body to keep HTTP/1.1 keep-alive stream aligned (bounded by MAX_BODY_BYTES)
                try:
                    self._read_body()
                except (_InvalidContentLength, _BodyTooLarge):
                    pass
                extra_headers["Connection"] = "close"
                self._send_json(
                    401,
                    {"ok": False, "error": "unauthorized", "message": "Invalid or missing Bearer token"},
                    extra_headers=extra_headers,
                )
                self.close_connection = True
                return False, False

            def do_OPTIONS(self) -> None:  # noqa: N802
                self._send_empty(204)

            def _landing_html(self) -> str:
                base = (
                    hub.oauth._effective_issuer(self._base_url())
                    if hub.oauth.enabled
                    else self._base_url()
                )
                return (
                    "<!doctype html><html lang=\"en\"><head>"
                    "<meta charset=\"utf-8\">"
                    "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
                    "<title>Swarm Task Hub</title>"
                    "<link rel=\"icon\" type=\"image/png\" sizes=\"256x256\" href=\"/icon.png\">"
                    "<link rel=\"icon\" type=\"image/png\" href=\"/favicon.png\">"
                    "<link rel=\"shortcut icon\" href=\"/favicon.ico\">"
                    "<link rel=\"apple-touch-icon\" sizes=\"180x180\" href=\"/apple-touch-icon.png\">"
                    f"<meta property=\"og:title\" content=\"Swarm Task Hub\">"
                    f"<meta property=\"og:image\" content=\"{base}/icon.png\">"
                    "</head><body style=\"font-family:system-ui,-apple-system,sans-serif;max-width:520px;margin:64px auto;padding:24px;text-align:center\">"
                    "<img src=\"/icon.png\" width=\"96\" height=\"96\" alt=\"Swarm Task Hub\" style=\"border-radius:20px\">"
                    "<h1>Swarm Task Hub</h1>"
                    f"<p>Unified Multi-Device MCP Hub (v{__version__}). Endpoint: <code>/mcp</code></p>"
                    "</body></html>"
                )

            def do_HEAD(self) -> None:  # noqa: N802
                path = urlparse(self.path).path
                if path in {"/icon.png", "/favicon.png", "/apple-touch-icon.png"}:
                    self._send_static_asset("icon.png", "image/png", head_only=True)
                    return
                if path == "/favicon.ico":
                    self._send_static_asset("favicon.ico", "image/vnd.microsoft.icon", head_only=True)
                    return
                if path == "/":
                    raw = self._landing_html().encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    return
                self._send_empty(405)

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                path = parsed.path

                if path in {"/icon.png", "/favicon.png", "/apple-touch-icon.png"}:
                    self._send_static_asset("icon.png", "image/png")
                    return

                if path == "/favicon.ico":
                    self._send_static_asset("favicon.ico", "image/vnd.microsoft.icon")
                    return

                if path == "/":
                    self._send_html(200, self._landing_html())
                    return

                if path == "/health":
                    online = hub.registry.list_devices(include_offline=False)
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "service": "swarm-hub-mcp",
                            "version": __version__,
                            "online_devices": len(online),
                            "trusted_mode": hub.registry.key_store.trusted_mode,
                            "oauth_enabled": hub.oauth.enabled,
                        },
                    )
                    return

                if path == "/.well-known/oauth-authorization-server" and hub.oauth.enabled:
                    self._send_json(200, hub.oauth.authorization_server_metadata(self._base_url()))
                    return

                if path in {"/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp"} and hub.oauth.enabled:
                    self._send_json(200, hub.oauth.protected_resource_metadata(self._base_url()))
                    return

                if path == "/oauth/authorize" and hub.oauth.enabled:
                    qs = parse_qs(parsed.query, keep_blank_values=True)
                    params = {k: v[0] for k, v in qs.items() if v}
                    self._send_html(200, hub.oauth.render_authorize_page(params))
                    return

                if path == "/mcp":
                    self._send_json(405, {"ok": False, "error": "method_not_allowed"})
                    return
                self._send_json(404, {"ok": False, "error": "not_found"})

            def do_DELETE(self) -> None:  # noqa: N802
                path = urlparse(self.path).path
                if path == "/mcp":
                    sid = self.headers.get("Mcp-Session-Id") or self.headers.get("mcp-session-id")
                    if sid:
                        with hub._lock:
                            hub._sessions.discard(sid)
                    self._send_empty(204)
                    return
                if path.startswith("/devices/"):
                    dev_id = unquote(path[len("/devices/") :]).strip()
                    admin_key = (
                        self.headers.get("X-Admin-Key")
                        or self.headers.get("x-admin-key")
                        or _extract_bearer(self.headers)
                    )
                    _, code, resp = hub.registry.unregister_device(
                        dev_id, auth_token=admin_key, require_admin=True
                    )
                    self._send_json(code, resp)
                    return
                self._send_json(404, {"ok": False, "error": "not_found"})

            def do_POST(self) -> None:  # noqa: N802
                try:
                    self._handle_post()
                except _InvalidContentLength as exc:
                    self.close_connection = True
                    self._send_json(
                        400,
                        {"ok": False, "error": "invalid_content_length", "message": str(exc)},
                        extra_headers={"Connection": "close"},
                    )
                except _BodyTooLarge as exc:
                    self.close_connection = True
                    self._send_json(
                        413,
                        {"ok": False, "error": "payload_too_large", "message": str(exc)},
                        extra_headers={"Connection": "close"},
                    )

            def _handle_post(self) -> None:
                path = urlparse(self.path).path

                if path == "/oauth/register" and hub.oauth.enabled:
                    ok, payload = self._read_json()
                    if not ok or not isinstance(payload, dict):
                        self._send_json(400, {"error": "invalid_request", "error_description": str(payload)})
                        return
                    code, resp = hub.oauth.register_client(payload)
                    self._send_json(code, resp)
                    return

                if path == "/oauth/authorize" and hub.oauth.enabled:
                    form = self._read_form_or_json()
                    ok, result = hub.oauth.approve_authorization(form)
                    if not ok:
                        self._send_html(403, hub.oauth.render_authorize_page(form, error=result))
                        return
                    self._send_empty(302, extra_headers={"Location": result})
                    return

                if path == "/oauth/token" and hub.oauth.enabled:
                    form = self._read_form_or_json()
                    basic_auth = _extract_basic_auth(self.headers)
                    code, resp = hub.oauth.exchange_token(form, basic_auth=basic_auth)
                    self._send_json(code, resp, extra_headers={"Cache-Control": "no-store"})
                    return

                if path == "/oauth/revoke" and hub.oauth.enabled:
                    form = self._read_form_or_json()
                    hub.oauth.revoke_token(form.get("token"))
                    self._send_json(200, {"ok": True})
                    return

                if path == "/register":
                    ok, payload = self._read_json()
                    if not ok or not isinstance(payload, dict):
                        self._send_json(400, {"ok": False, "error": "invalid_json", "message": str(payload)})
                        return
                    auth = _extract_bearer(self.headers)
                    _, code, resp = hub.registry.register_node(payload, auth_token=auth)
                    self._send_json(code, resp)
                    return

                if path == "/unregister":
                    ok, payload = self._read_json()
                    if not ok or not isinstance(payload, dict):
                        self._send_json(400, {"ok": False, "error": "invalid_json", "message": str(payload)})
                        return
                    device = str(payload.get("device") or payload.get("id") or "").strip()
                    auth = _extract_bearer(self.headers) or self.headers.get("X-Device-Key")
                    _, code, resp = hub.registry.unregister_device(device, auth_token=auth)
                    self._send_json(code, resp)
                    return

                if path == "/rpc/poll":
                    ok, payload = self._read_json()
                    if not ok or not isinstance(payload, dict):
                        self._send_json(400, {"ok": False, "error": "invalid_json", "message": str(payload)})
                        return
                    device = str(payload.get("device") or payload.get("id") or "").strip()
                    raw_timeout = payload.get("timeout_seconds", 15.0)
                    if isinstance(raw_timeout, bool):
                        self._send_json(
                            400,
                            {"ok": False, "error": "invalid_timeout_seconds", "message": "timeout_seconds must be a number"},
                        )
                        return
                    try:
                        timeout = float(raw_timeout)
                    except (TypeError, ValueError):
                        self._send_json(
                            400,
                            {"ok": False, "error": "invalid_timeout_seconds", "message": "timeout_seconds must be a number"},
                        )
                        return
                    if not math.isfinite(timeout):
                        self._send_json(
                            400,
                            {"ok": False, "error": "invalid_timeout_seconds", "message": "timeout_seconds must be finite"},
                        )
                        return
                    timeout = max(0.1, min(60.0, timeout))
                    auth = _extract_bearer(self.headers) or self.headers.get("X-Device-Key")
                    code, resp = hub.registry.poll_next_call(device, auth_token=auth, timeout_seconds=timeout)
                    self._send_json(code, resp)
                    return

                if path == "/rpc/result":
                    ok, payload = self._read_json()
                    if not ok or not isinstance(payload, dict):
                        self._send_json(400, {"ok": False, "error": "invalid_json", "message": str(payload)})
                        return
                    device = str(payload.get("device") or payload.get("id") or "").strip()
                    call_id = str(payload.get("call_id") or "").strip()
                    result_obj = payload.get("payload") if isinstance(payload.get("payload"), dict) else {}
                    auth = _extract_bearer(self.headers) or self.headers.get("X-Device-Key")
                    code, resp = hub.registry.submit_call_result(device, call_id, result_obj, auth_token=auth)
                    self._send_json(code, resp)
                    return

                if path == "/mint-key":
                    ok, payload = self._read_json()
                    if not ok or not isinstance(payload, dict):
                        self._send_json(400, {"ok": False, "error": "invalid_json", "message": str(payload)})
                        return
                    admin_key = (
                        payload.get("admin_key")
                        or self.headers.get("X-Admin-Key")
                        or self.headers.get("x-admin-key")
                        or _extract_bearer(self.headers)
                    )
                    if not hub.registry.key_store.is_admin(admin_key):
                        self._send_json(
                            403,
                            {"ok": False, "error": "admin_key_required", "message": "Valid admin_key required"},
                        )
                        return
                    device = str(payload.get("device", "")).strip()
                    if not device:
                        self._send_json(400, {"ok": False, "error": "missing_device"})
                        return
                    if hub.registry.get_device(device) is None:
                        self._send_json(404, {"ok": False, "error": "device_not_found", "message": f"Unknown device: '{device}'"})
                        return
                    raw_ttl = payload.get("ttl_seconds", 3600)
                    if isinstance(raw_ttl, bool):
                        self._send_json(
                            400,
                            {"ok": False, "error": "invalid_ttl_seconds", "message": "ttl_seconds must be an integer"},
                        )
                        return
                    try:
                        ttl = int(raw_ttl)
                    except (TypeError, ValueError):
                        self._send_json(
                            400,
                            {"ok": False, "error": "invalid_ttl_seconds", "message": "ttl_seconds must be an integer"},
                        )
                        return
                    label = str(payload.get("label", ""))
                    minted = hub.registry.key_store.mint_key(device, ttl, label=label)
                    self._send_json(200, {"ok": True, **minted})
                    return

                if path == "/mcp":
                    auth_ok, is_oauth_admin = self._check_mcp_bearer()
                    if not auth_ok:
                        return
                    ok, payload = self._read_json()
                    if not ok:
                        self._send_json(
                            400,
                            {
                                "jsonrpc": "2.0",
                                "id": None,
                                "error": {"code": -32700, "message": f"Parse error: {payload}"},
                            },
                        )
                        return

                    extra_headers: dict[str, str] = {}
                    sid = self.headers.get("Mcp-Session-Id") or self.headers.get("mcp-session-id")

                    public_base = (
                        hub.oauth._effective_issuer(self._base_url())
                        if hub.oauth.enabled
                        else self._base_url()
                    )

                    if isinstance(payload, list):
                        responses = []
                        for item in payload:
                            if isinstance(item, dict):
                                r = hub.mcp.handle_message(
                                    item, trusted_admin=is_oauth_admin, public_base_url=public_base
                                )
                                if r is not None:
                                    responses.append(r)
                        if not responses:
                            self._send_empty(202, extra_headers=extra_headers)
                        else:
                            self._send_json(200, responses, extra_headers=extra_headers)
                        return

                    if not isinstance(payload, dict):
                        self._send_json(
                            400,
                            {
                                "jsonrpc": "2.0",
                                "id": None,
                                "error": {"code": -32600, "message": "Invalid Request"},
                            },
                        )
                        return

                    if payload.get("method") == "initialize" and not sid:
                        sid = secrets.token_hex(16)
                        with hub._lock:
                            hub._sessions.add(sid)
                        extra_headers["Mcp-Session-Id"] = sid
                    elif sid:
                        extra_headers["Mcp-Session-Id"] = sid

                    resp = hub.mcp.handle_message(
                        payload, trusted_admin=is_oauth_admin, public_base_url=public_base
                    )
                    if resp is None:
                        self._send_empty(202, extra_headers=extra_headers)
                    else:
                        self._send_json(200, resp, extra_headers=extra_headers)
                    return

                self._send_json(404, {"ok": False, "error": "not_found"})

        return ThreadingHTTPServer((self.host, self.port), Handler)

    def start_background(self) -> None:
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def serve_forever(self) -> None:
        try:
            self._server.serve_forever()
        finally:
            self.stop()

    def stop(self) -> None:
        try:
            self._server.shutdown()
            self._server.server_close()
        except Exception:  # noqa: BLE001
            pass
