"""Upstream proxy clients for native `hubctl node` RPC and `type=mcp_http` MCP servers."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from typing import Any


def _parse_json_or_sse(raw_body: str, content_type: str) -> dict[str, Any]:
    ct = (content_type or "").lower()
    if "text/event-stream" in ct or raw_body.lstrip().startswith("event:") or raw_body.lstrip().startswith("data:"):
        last_payload: dict[str, Any] | None = None
        for line in raw_body.splitlines():
            line = line.strip()
            if line.startswith("data:"):
                payload = line[5:].strip()
                if not payload or payload == "[DONE]":
                    continue
                try:
                    last_payload = json.loads(payload)
                except json.JSONDecodeError:
                    continue
        if last_payload is not None:
            return last_payload
    return json.loads(raw_body)


def _post_json(
    url: str,
    payload: dict[str, Any],
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 30.0,
) -> tuple[int, dict[str, str], str]:
    body = json.dumps(payload).encode("utf-8")
    req_headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=body, headers=req_headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, resp_headers, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        resp_headers = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
        text = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        return exc.code, resp_headers, text


def call_native_node(
    url: str,
    tool: str,
    arguments: dict[str, Any],
    *,
    node_token: str | None = None,
    timeout: float = 60.0,
) -> dict[str, Any]:
    """Send a tool RPC call to a native `hubctl node` HTTP server."""
    rpc_url = url.rstrip("/")
    if not rpc_url.endswith("/rpc"):
        rpc_url = f"{rpc_url}/rpc"
    headers: dict[str, str] = {}
    if node_token:
        headers["Authorization"] = f"Bearer {node_token}"
    status, _resp_headers, text = _post_json(
        rpc_url,
        {"tool": tool, "arguments": arguments},
        headers=headers,
        timeout=timeout,
    )
    try:
        data = json.loads(text) if text else {}
    except json.JSONDecodeError:
        return {
            "isError": True,
            "error": "node_bad_response",
            "status": status,
            "message": text[:500],
        }
    if status >= 400 or not data.get("ok", True):
        return {
            "isError": True,
            "error": data.get("error", f"node_http_{status}"),
            "status": status,
            "message": data.get("message", text[:500]),
        }
    return data.get("result", data)


class McpHttpUpstreamClient:
    """Minimal Streamable HTTP MCP proxy client for `type=mcp_http` upstream devices (e.g. Gemini Bridge)."""

    def __init__(
        self,
        url: str,
        *,
        bearer_token: str | None = None,
        extra_headers: dict[str, str] | None = None,
        tool_map: dict[str, str] | None = None,
        timeout: float = 60.0,
    ) -> None:
        self.url = url.rstrip("/")
        self.bearer_token = bearer_token
        self.extra_headers = dict(extra_headers or {})
        self.tool_map = dict(tool_map or {})
        self.timeout = timeout
        self._session_id: str | None = None
        self._initialized = False
        self._lock = threading.Lock()
        self._next_id = 1

    def _headers(self) -> dict[str, str]:
        h = dict(self.extra_headers)
        if self.bearer_token:
            h["Authorization"] = f"Bearer {self.bearer_token}"
        if self._session_id:
            h["Mcp-Session-Id"] = self._session_id
        return h

    def _rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        with self._lock:
            req_id = self._next_id
            self._next_id += 1
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            payload["params"] = params
        status, resp_headers, raw = _post_json(
            self.url,
            payload,
            headers=self._headers(),
            timeout=self.timeout,
        )
        sid = resp_headers.get("mcp-session-id")
        if sid:
            self._session_id = sid
        if status >= 400:
            raise RuntimeError(f"upstream_http_{status}: {raw[:400]}")
        if not raw.strip():
            return {}
        return _parse_json_or_sse(raw, resp_headers.get("content-type", ""))

    def ensure_initialized(self) -> None:
        if self._initialized:
            return
        resp = self._rpc(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "swarm-hub-proxy", "version": "0.5.0"},
            },
        )
        if "error" not in resp:
            self._initialized = True

    def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.ensure_initialized()
        mapped_name = self.tool_map.get(tool_name, tool_name)
        clean_args = {k: v for k, v in arguments.items() if k not in {"device", "device_key"}}
        resp = self._rpc(
            "tools/call",
            {"name": mapped_name, "arguments": clean_args},
        )
        if "error" in resp:
            err = resp["error"]
            msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
            return {
                "isError": True,
                "error": "upstream_rpc_error",
                "message": msg,
            }
        result = resp.get("result", {})
        if isinstance(result, dict):
            return result
        return {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]}
