"""Device registry supporting static `devices.json`, dynamic `push`/`pull` nodes, immediate unregister, and `mcp_http` proxies."""

from __future__ import annotations

import json
import queue
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .device_ops import DEFAULT_CAPABILITIES
from .proxy import McpHttpUpstreamClient, call_native_node
from .security import KeyStore, constant_time_eq, resolve_secret_value

_PULL_STOP_SENTINEL: dict[str, Any] = {}


@dataclass
class DeviceRecord:
    device_id: str
    device_type: str  # "node" or "mcp_http"
    url: str
    transport: str = "push"  # "push" (Hub -> Node HTTP) or "pull" (Node -> Hub long-poll)
    capabilities: list[str] = field(default_factory=lambda: list(DEFAULT_CAPABILITIES))
    platform: str = ""
    roots: list[str] = field(default_factory=list)
    description: str = ""
    static: bool = False
    last_seen: float = 0.0
    node_token: str | None = None
    upstream_headers: dict[str, str] = field(default_factory=dict)
    tool_map: dict[str, str] = field(default_factory=dict)
    proxy_client: McpHttpUpstreamClient | None = None


@dataclass
class _PendingCall:
    call_id: str
    event: threading.Event = field(default_factory=threading.Event)
    result: dict[str, Any] | None = None


class DeviceRegistry:
    """Thread-safe multi-device registry with strict key isolation and pull-mode NAT traversal."""

    def __init__(
        self,
        *,
        admin_key: str | None = None,
        bearer_token: str | None = None,
        register_token: str | None = None,
        trusted_mode: bool = False,
        heartbeat_ttl_seconds: float = 60.0,
        oauth_enabled: bool = False,
        oauth_issuer: str = "",
        oauth_passphrase: str | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self.key_store = KeyStore(admin_key=admin_key, trusted_mode=trusted_mode)
        self.bearer_token: str | None = bearer_token or None
        self.register_token: str | None = register_token or None
        self.heartbeat_ttl_seconds: float = max(5.0, float(heartbeat_ttl_seconds))
        self.oauth_enabled: bool = bool(oauth_enabled)
        self.oauth_issuer: str = oauth_issuer or ""
        self.oauth_passphrase: str | None = oauth_passphrase or admin_key or None
        self._devices: dict[str, DeviceRecord] = {}
        self._pull_queues: dict[str, queue.Queue[dict[str, Any]]] = {}
        self._pending_calls: dict[str, tuple[str, _PendingCall]] = {}

    @classmethod
    def from_config_file(
        cls,
        path: str | Path,
        *,
        admin_key_override: str | None = None,
        bearer_token_override: str | None = None,
        trusted_mode_override: bool | None = None,
        oauth_enabled_override: bool | None = None,
        oauth_issuer_override: str | None = None,
    ) -> "DeviceRegistry":
        cfg_path = Path(path).expanduser()
        data = json.loads(cfg_path.read_text(encoding="utf-8"))

        admin_key = admin_key_override or resolve_secret_value(
            data.get("admin_key"), data.get("admin_key_env")
        )
        bearer_token = bearer_token_override or resolve_secret_value(
            data.get("bearer_token"), data.get("bearer_token_env")
        )
        register_token = resolve_secret_value(
            data.get("register_token"), data.get("register_token_env")
        )
        oauth_cfg = data.get("oauth") if isinstance(data.get("oauth"), dict) else {}
        oauth_enabled = (
            bool(oauth_enabled_override)
            if oauth_enabled_override is not None
            else bool(oauth_cfg.get("enabled", False))
        )
        oauth_issuer = oauth_issuer_override or str(oauth_cfg.get("issuer", ""))
        oauth_passphrase = resolve_secret_value(
            oauth_cfg.get("passphrase"), oauth_cfg.get("passphrase_env")
        )
        trusted_mode = (
            bool(trusted_mode_override)
            if trusted_mode_override is not None
            else bool(data.get("trusted_mode", False))
        )
        ttl = float(data.get("heartbeat_ttl_seconds", 60.0))

        reg = cls(
            admin_key=admin_key,
            bearer_token=bearer_token,
            register_token=register_token,
            trusted_mode=trusted_mode,
            heartbeat_ttl_seconds=ttl,
            oauth_enabled=oauth_enabled,
            oauth_issuer=oauth_issuer,
            oauth_passphrase=oauth_passphrase,
        )

        raw_devices = data.get("devices", {})
        items: list[tuple[str, dict[str, Any]]] = []
        if isinstance(raw_devices, dict):
            for dev_id, entry in raw_devices.items():
                if isinstance(entry, dict):
                    items.append((dev_id, entry))
        elif isinstance(raw_devices, list):
            for entry in raw_devices:
                if isinstance(entry, dict) and entry.get("id"):
                    items.append((str(entry["id"]), entry))

        for dev_id, entry in items:
            reg.register_static(dev_id, entry)

        return reg

    def register_static(self, device_id: str, entry: dict[str, Any]) -> DeviceRecord:
        dev_type = str(entry.get("type", "node")).strip()
        if dev_type not in {"node", "mcp_http"}:
            raise ValueError(f"Unsupported device type '{dev_type}' for '{device_id}'")
        transport = str(entry.get("transport", "push")).strip().lower() or "push"
        url = str(entry.get("url", "")).strip()
        if transport != "pull" and not url:
            raise ValueError(f"Device '{device_id}' missing required 'url'")

        device_key = resolve_secret_value(entry.get("device_key"), entry.get("device_key_env"))
        node_token = resolve_secret_value(entry.get("node_token"), entry.get("node_token_env"))
        upstream_bearer = resolve_secret_value(entry.get("bearer_token"), entry.get("bearer_token_env"))

        extra_headers = {}
        for k, v in (entry.get("headers") or {}).items():
            resolved = resolve_secret_value(str(v))
            if resolved:
                extra_headers[str(k)] = resolved

        caps = [str(c) for c in (entry.get("capabilities") or DEFAULT_CAPABILITIES)]
        roots = [str(r) for r in (entry.get("roots") or [])]
        tool_map = {str(k): str(v) for k, v in (entry.get("tool_map") or {}).items()}

        proxy_client: McpHttpUpstreamClient | None = None
        if dev_type == "mcp_http":
            proxy_client = McpHttpUpstreamClient(
                url,
                bearer_token=upstream_bearer,
                extra_headers=extra_headers,
                tool_map=tool_map,
            )

        rec = DeviceRecord(
            device_id=device_id,
            device_type=dev_type,
            url=url.rstrip("/"),
            transport=transport,
            capabilities=caps,
            platform=str(entry.get("platform", "")),
            roots=roots,
            description=str(entry.get("description", "")),
            static=True,
            last_seen=time.time(),
            node_token=node_token or device_key,
            upstream_headers=extra_headers,
            tool_map=tool_map,
            proxy_client=proxy_client,
        )
        with self._lock:
            self._devices[device_id] = rec
            if transport == "pull" and device_id not in self._pull_queues:
                self._pull_queues[device_id] = queue.Queue()
            if device_key:
                self.key_store.set_device_key(device_id, device_key)
        return rec

    def _auth_node_token(self, device_id: str, auth_token: str | None) -> bool:
        expected_dev_key = self.key_store.get_device_key(device_id)
        rec = self._devices.get(device_id)
        expected_node_tok = rec.node_token if rec else None
        if self.register_token and constant_time_eq(auth_token, self.register_token):
            return True
        if expected_dev_key and constant_time_eq(auth_token, expected_dev_key):
            return True
        if expected_node_tok and constant_time_eq(auth_token, expected_node_tok):
            return True
        if self.key_store.is_admin(auth_token):
            return True
        return not (self.register_token or expected_dev_key or expected_node_tok)

    def register_node(
        self,
        payload: dict[str, Any],
        *,
        auth_token: str | None = None,
    ) -> tuple[bool, int, dict[str, Any]]:
        device_id = str(payload.get("device") or payload.get("id") or "").strip()
        transport = str(payload.get("transport") or "push").strip().lower()
        if transport not in {"push", "pull"}:
            return False, 400, {"ok": False, "error": "invalid_transport", "message": "transport must be 'push' or 'pull'"}
        url = str(payload.get("url") or "").strip().rstrip("/")
        if not device_id or (transport == "push" and not url):
            return False, 400, {"ok": False, "error": "invalid_registration", "message": "device (and url for push mode) are required"}

        if self.register_token:
            expected_dev_key = self.key_store.get_device_key(device_id)
            if not (
                constant_time_eq(auth_token, self.register_token)
                or (expected_dev_key and constant_time_eq(auth_token, expected_dev_key))
            ):
                return False, 403, {"ok": False, "error": "forbidden", "message": "Invalid register_token"}

        caps = [str(c) for c in (payload.get("capabilities") or DEFAULT_CAPABILITIES)]
        roots = [str(r) for r in (payload.get("roots") or [])]
        platform_str = str(payload.get("platform", ""))
        description = str(payload.get("description", ""))
        node_token = payload.get("node_token") or payload.get("device_key")
        device_key = payload.get("device_key")

        now = time.time()
        with self._lock:
            existing = self._devices.get(device_id)
            if existing is not None:
                if not self.register_token and self._is_online(existing, now):
                    expected_dev_key = self.key_store.get_device_key(device_id)
                    has_valid_auth = bool(auth_token) and bool(
                        (expected_dev_key and constant_time_eq(auth_token, expected_dev_key))
                        or (existing.node_token and constant_time_eq(auth_token, existing.node_token))
                        or self.key_store.is_admin(auth_token)
                    )
                    if not has_valid_auth:
                        return False, 403, {
                            "ok": False,
                            "error": "forbidden",
                            "message": f"Device '{device_id}' is already online; valid token required to overwrite",
                        }
                existing.url = url
                existing.transport = transport
                existing.capabilities = caps
                existing.platform = platform_str or existing.platform
                existing.roots = roots or existing.roots
                existing.description = description or existing.description
                existing.last_seen = now
                if node_token and not existing.node_token:
                    existing.node_token = str(node_token)
                if device_key and not self.key_store.get_device_key(device_id):
                    self.key_store.set_device_key(device_id, str(device_key))
                rec = existing
            else:
                rec = DeviceRecord(
                    device_id=device_id,
                    device_type="node",
                    url=url,
                    transport=transport,
                    capabilities=caps,
                    platform=platform_str,
                    roots=roots,
                    description=description,
                    static=False,
                    last_seen=now,
                    node_token=str(node_token) if node_token else None,
                )
                self._devices[device_id] = rec
                if device_key:
                    self.key_store.set_device_key(device_id, str(device_key))
            if transport == "pull" and device_id not in self._pull_queues:
                self._pull_queues[device_id] = queue.Queue()

        return True, 200, {
            "ok": True,
            "device": rec.device_id,
            "transport": rec.transport,
            "status": "online",
            "heartbeat_ttl_seconds": self.heartbeat_ttl_seconds,
        }

    def _fail_pending_for_device(self, device_id: str, reason: str) -> None:
        to_fail: list[_PendingCall] = []
        pull_queue: queue.Queue[dict[str, Any]] | None = None
        with self._lock:
            for call_id, (dev, pending) in list(self._pending_calls.items()):
                if dev == device_id:
                    self._pending_calls.pop(call_id, None)
                    to_fail.append(pending)
            pull_queue = self._pull_queues.pop(device_id, None)
        if pull_queue is not None:
            pull_queue.put(_PULL_STOP_SENTINEL)
        for pending in to_fail:
            pending.result = {
                "isError": True,
                "error": "device_offline",
                "status": 503,
                "message": reason,
            }
            pending.event.set()

    def unregister_device(
        self,
        device_id: str,
        *,
        auth_token: str | None = None,
        require_admin: bool = False,
    ) -> tuple[bool, int, dict[str, Any]]:
        device_id = device_id.strip()
        with self._lock:
            rec = self._devices.get(device_id)
            if rec is None:
                return False, 404, {"ok": False, "error": "device_not_found", "message": f"Unknown device: '{device_id}'"}
            if require_admin:
                if not self.key_store.is_admin(auth_token):
                    return False, 403, {"ok": False, "error": "admin_key_required", "message": "Valid admin_key required"}
            else:
                if not self._auth_node_token(device_id, auth_token):
                    return False, 403, {"ok": False, "error": "forbidden", "message": "Invalid token for unregister"}
            self._devices.pop(device_id, None)
        self._fail_pending_for_device(device_id, f"Device '{device_id}' unregistered and went offline")
        return True, 200, {"ok": True, "device": device_id, "status": "removed"}

    def poll_next_call(
        self,
        device_id: str,
        *,
        auth_token: str | None = None,
        timeout_seconds: float = 15.0,
    ) -> tuple[int, dict[str, Any]]:
        device_id = device_id.strip()
        with self._lock:
            rec = self._devices.get(device_id)
            if rec is None:
                return 404, {"ok": False, "error": "device_not_found", "message": f"Unknown device: '{device_id}'"}
            if not self._auth_node_token(device_id, auth_token):
                return 403, {"ok": False, "error": "forbidden", "message": "Invalid token for poll"}
            rec.last_seen = time.time()
            q = self._pull_queues.setdefault(device_id, queue.Queue())

        wait_s = max(0.1, min(30.0, float(timeout_seconds)))
        try:
            item = q.get(timeout=wait_s)
            if item is _PULL_STOP_SENTINEL:
                q.put(_PULL_STOP_SENTINEL)
                return 404, {
                    "ok": False,
                    "error": "device_not_found",
                    "message": f"Device '{device_id}' unregistered and went offline",
                }
            with self._lock:
                if device_id in self._devices:
                    self._devices[device_id].last_seen = time.time()
            return 200, {"ok": True, "call": item}
        except queue.Empty:
            with self._lock:
                if device_id in self._devices:
                    self._devices[device_id].last_seen = time.time()
            return 200, {"ok": True, "call": None}

    def submit_call_result(
        self,
        device_id: str,
        call_id: str,
        result_payload: dict[str, Any],
        *,
        auth_token: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        device_id = device_id.strip()
        with self._lock:
            rec = self._devices.get(device_id)
            if rec is None:
                return 404, {"ok": False, "error": "device_not_found", "message": f"Unknown device: '{device_id}'"}
            if not self._auth_node_token(device_id, auth_token):
                return 403, {"ok": False, "error": "forbidden", "message": "Invalid token for result"}
            rec.last_seen = time.time()
            entry = self._pending_calls.pop(call_id, None)
        if entry is None:
            return 404, {"ok": False, "error": "call_not_found", "message": f"Unknown or expired call_id '{call_id}'"}
        owner_dev, pending = entry
        if owner_dev != device_id:
            with self._lock:
                self._pending_calls[call_id] = entry
            return 403, {"ok": False, "error": "device_key_mismatch", "message": "call_id belongs to another device"}
        pending.result = result_payload
        pending.event.set()
        return 200, {"ok": True, "call_id": call_id}

    def get_device(self, device_id: str) -> DeviceRecord | None:
        with self._lock:
            return self._devices.get(device_id)

    def _is_online(self, rec: DeviceRecord, now: float) -> bool:
        if rec.device_type == "mcp_http" or rec.static:
            return True
        return (now - rec.last_seen) <= self.heartbeat_ttl_seconds

    def list_devices(self, *, include_offline: bool = False) -> list[dict[str, Any]]:
        """Return safe device metadata list. NEVER leaks any key or token."""
        now = time.time()
        items: list[dict[str, Any]] = []
        with self._lock:
            for dev_id in sorted(self._devices.keys()):
                rec = self._devices[dev_id]
                online = self._is_online(rec, now)
                if not online and not include_offline:
                    continue
                items.append(
                    {
                        "device": rec.device_id,
                        "type": rec.device_type,
                        "transport": rec.transport,
                        "status": "online" if online else "offline",
                        "capabilities": list(rec.capabilities),
                        "platform": rec.platform,
                        "roots": list(rec.roots),
                        "description": rec.description,
                        "auth_required": not self.key_store.trusted_mode,
                        "has_static_key": bool(self.key_store.get_device_key(rec.device_id)),
                        "last_seen_iso": (
                            time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(rec.last_seen))
                            if rec.last_seen > 0
                            else None
                        ),
                    }
                )
        return items

    def invoke_tool(
        self,
        *,
        device: str,
        device_key: str | None,
        tool: str,
        arguments: dict[str, Any],
        rpc_timeout_seconds: float = 30.0,
    ) -> dict[str, Any]:
        """Authorize `device_key` strictly for `device`, then route to push node, pull node, or `mcp_http` upstream."""
        rec = self.get_device(device)
        if rec is None:
            return {
                "isError": True,
                "error": "device_not_found",
                "status": 404,
                "message": f"Unknown device: '{device}'",
            }

        ok, err_code, detail = self.key_store.authorize_device(device, device_key)
        if not ok:
            return {
                "isError": True,
                "error": err_code,
                "status": 403,
                "message": detail,
            }

        now = time.time()
        if not self._is_online(rec, now):
            return {
                "isError": True,
                "error": "device_offline",
                "status": 503,
                "message": f"Device '{device}' heartbeat expired (offline)",
            }

        clean_args = {k: v for k, v in arguments.items() if k not in {"device", "device_key"}}

        if rec.device_type == "mcp_http":
            if rec.proxy_client is None:
                return {
                    "isError": True,
                    "error": "proxy_not_configured",
                    "status": 500,
                    "message": f"Upstream MCP proxy client missing for '{device}'",
                }
            try:
                return rec.proxy_client.call_tool(tool, clean_args)
            except Exception as exc:  # noqa: BLE001
                return {
                    "isError": True,
                    "error": "upstream_error",
                    "status": 502,
                    "message": str(exc),
                }

        if rec.transport == "pull":
            call_id = f"rpc_{secrets.token_hex(12)}"
            pending = _PendingCall(call_id=call_id)
            with self._lock:
                q = self._pull_queues.setdefault(device, queue.Queue())
                self._pending_calls[call_id] = (device, pending)
            q.put({"call_id": call_id, "tool": tool, "arguments": clean_args})
            signaled = pending.event.wait(timeout=max(1.0, float(rpc_timeout_seconds)))
            if not signaled or pending.result is None:
                with self._lock:
                    self._pending_calls.pop(call_id, None)
                return {
                    "isError": True,
                    "error": "rpc_timeout",
                    "status": 504,
                    "message": f"Timed out waiting for pull node '{device}' to respond",
                }
            res = pending.result
            if res.get("ok") is True and "result" in res:
                return {"isError": False, "content": [{"type": "text", "text": json.dumps(res["result"], ensure_ascii=False)}], "structured": res["result"]}
            return {
                "isError": True,
                "error": res.get("error", "tool_error"),
                "status": res.get("status", 500),
                "message": res.get("message", "Tool execution failed"),
            }

        return call_native_node(
            rec.url,
            tool,
            clean_args,
            node_token=rec.node_token,
        )
