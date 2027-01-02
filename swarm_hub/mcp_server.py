"""Zero-dependency Unified Hub MCP Server (JSON-RPC 2.0) for stdio and Streamable HTTP."""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .registry import DeviceRegistry
from .security import redact_dict

PROTOCOL_VERSION = "2024-11-05"
_SUPPORTED_PROTOCOLS = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}
_CACHED_DATA_ICON: str | None = None


def _server_icons(public_base_url: str | None = None) -> list[dict[str, Any]]:
    global _CACHED_DATA_ICON
    static_dir = Path(__file__).resolve().parent / "static"
    if _CACHED_DATA_ICON is None:
        raw = b""
        for fname in ("icon-96.png", "icon.png"):
            try:
                raw = (static_dir / fname).read_bytes()
                if raw:
                    break
            except OSError:
                continue
        _CACHED_DATA_ICON = f"data:image/png;base64,{base64.b64encode(raw).decode('ascii')}" if raw else ""
    icons: list[dict[str, Any]] = []
    if _CACHED_DATA_ICON:
        icons.append(
            {
                "src": _CACHED_DATA_ICON,
                "mimeType": "image/png",
                "sizes": ["96x96"],
            }
        )
    return icons

_DEVICE_AUTH_PROPS: dict[str, Any] = {
    "device": {"type": "string", "description": "Target device ID registered in the Hub."},
    "device_key": {
        "type": "string",
        "description": "Per-device key (static or minted) or admin_key. Optional only in local trusted mode.",
    },
}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "hub_list_devices",
        "description": "List online devices registered with this Hub and their capability summaries. Never returns any secret keys.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_offline": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "hub_mint_device_key",
        "description": "Mint a short-lived task key strictly scoped to a single target device. Requires admin_key or local trusted mode.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "device": {"type": "string", "description": "Target device ID."},
                "ttl_seconds": {"type": "integer", "default": 3600, "description": "Key TTL in seconds (1 to 2592000)."},
                "label": {"type": "string", "default": "", "description": "Optional task/owner label."},
                "admin_key": {"type": "string", "description": "Hub admin_key (optional only in trusted mode)."},
            },
            "required": ["device"],
        },
    },
    {
        "name": "hub_read_file",
        "description": "Read a file on the target device (enforces allowed_roots and per-device key isolation). Supports 1-indexed start_line/line_limit (alias limit) with head truncation capped at 2000 lines or 50KB (51200 bytes) and a continuation footer; keeps offset/max_bytes backward compatible.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_DEVICE_AUTH_PROPS,
                "path": {"type": "string"},
                "offset": {"type": "integer", "default": 0},
                "max_bytes": {"type": "integer", "default": 51200},
                "start_line": {"type": "integer", "minimum": 1, "description": "1-indexed start line for UTF-8 line slicing."},
                "line_limit": {"type": "integer", "minimum": 1, "description": "Max lines to return (default 2000)."},
                "limit": {"type": "integer", "minimum": 1, "description": "Alias for line_limit."},
                "encoding": {"type": "string", "enum": ["utf8", "base64"], "default": "utf8"},
            },
            "required": ["device", "path"],
        },
    },
    {
        "name": "hub_write_file",
        "description": "Write or replace a file on the target device (enforces allowed_roots and per-device key isolation).",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_DEVICE_AUTH_PROPS,
                "path": {"type": "string"},
                "content": {"type": "string"},
                "overwrite": {"type": "boolean", "default": False},
                "encoding": {"type": "string", "enum": ["utf8", "base64"], "default": "utf8"},
            },
            "required": ["device", "path", "content"],
        },
    },
    {
        "name": "hub_apply_patch",
        "description": "Patch an existing file on the target device using exact old_text -> new_text replacements. Diffs exceeding 50KB are head-truncated with omitted byte count.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_DEVICE_AUTH_PROPS,
                "path": {"type": "string"},
                "old_text": {"type": "string"},
                "new_text": {"type": "string"},
                "edits": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "old_text": {"type": "string"},
                            "new_text": {"type": "string"},
                        },
                        "required": ["old_text", "new_text"],
                    },
                },
                "expected_sha256": {"type": "string"},
                "dry_run": {"type": "boolean", "default": False},
            },
            "required": ["device", "path"],
        },
    },
    {
        "name": "hub_list_directory",
        "description": "List entries in a directory on the target device.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_DEVICE_AUTH_PROPS,
                "path": {"type": "string", "default": "."},
                "limit": {"type": "integer", "default": 100},
                "offset": {"type": "integer", "default": 0},
            },
            "required": ["device"],
        },
    },
    {
        "name": "hub_search_files",
        "description": "Search filenames or text contents under a directory on the target device. Supports optional glob filter and head truncation footer showing omitted match count.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_DEVICE_AUTH_PROPS,
                "query": {"type": "string"},
                "path": {"type": "string", "default": "."},
                "max_results": {"type": "integer", "default": 50},
                "glob": {"type": "string", "description": "Optional filename/relative-path glob filter (e.g. '*.py')."},
                "is_regex": {"type": "boolean", "default": False},
                "filename_only": {"type": "boolean", "default": False},
            },
            "required": ["device", "query"],
        },
    },
    {
        "name": "hub_run_command",
        "description": "Run a shell command inside allowed_roots on the target device. Applies pi-agent tail truncation (last 2000 lines / 50KB) and saves full output to /tmp/swarm-hub-cmd-*.log when truncated.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_DEVICE_AUTH_PROPS,
                "command": {"type": "string"},
                "cwd": {"type": "string", "default": "."},
                "timeout_seconds": {"type": "number", "default": 30},
            },
            "required": ["device", "command"],
        },
    },
    {
        "name": "hub_git_read",
        "description": "Run a read-only Git command (status, log, diff, show, rev-parse, etc.) on the target device.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_DEVICE_AUTH_PROPS,
                "repo_path": {"type": "string", "default": "."},
                "action": {"type": "string", "default": "status"},
                "args": {"type": "array", "items": {"type": "string"}, "default": []},
                "max_output_chars": {"type": "integer", "default": 16000},
            },
            "required": ["device"],
        },
    },
    {
        "name": "hub_git_exec",
        "description": "Run a state-changing Git command (add, commit, switch, checkout, fetch, pull, push, etc.) on the target device.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_DEVICE_AUTH_PROPS,
                "repo_path": {"type": "string", "default": "."},
                "action": {"type": "string"},
                "args": {"type": "array", "items": {"type": "string"}, "default": []},
                "timeout_seconds": {"type": "number", "default": 30},
            },
            "required": ["device", "action"],
        },
    },
]

CROSS_DEVICE_TOOL_MAP: dict[str, str] = {
    "hub_read_file": "read_file",
    "hub_write_file": "write_file",
    "hub_apply_patch": "apply_patch",
    "hub_list_directory": "list_directory",
    "hub_search_files": "search_files",
    "hub_run_command": "run_command",
    "hub_git_read": "git_read",
    "hub_git_exec": "git_exec",
}


def _mcp_text(payload: Any, *, is_error: bool = False) -> dict[str, Any]:
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(payload, ensure_ascii=False, indent=2),
            }
        ],
        "isError": is_error,
    }


class HubMcpServer:
    """Protocol-agnostic MCP JSON-RPC 2.0 handler shared by HTTP and stdio transports."""

    def __init__(self, registry: DeviceRegistry) -> None:
        self.registry = registry

    def _handle_tool_call(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        trusted_admin: bool = False,
    ) -> dict[str, Any]:
        args = dict(arguments or {})

        if name == "hub_list_devices":
            include_offline = bool(args.get("include_offline", False))
            devices = redact_dict(self.registry.list_devices(include_offline=include_offline))
            return _mcp_text({"devices": devices, "count": len(devices)}, is_error=False)

        if name == "hub_mint_device_key":
            device = str(args.get("device", "")).strip()
            if not device:
                return _mcp_text({"error": "missing_device", "status": 400, "message": "device is required"}, is_error=True)
            if self.registry.get_device(device) is None:
                return _mcp_text({"error": "device_not_found", "status": 404, "message": f"Unknown device: '{device}'"}, is_error=True)
            admin_key = args.get("admin_key") or args.get("device_key")
            if not admin_key and trusted_admin:
                admin_key = self.registry.key_store._admin_key
            if not self.registry.key_store.is_admin(admin_key):
                return _mcp_text(
                    {
                        "error": "admin_key_required",
                        "status": 403,
                        "message": "hub_mint_device_key requires a valid admin_key or trusted mode",
                    },
                    is_error=True,
                )
            ttl = int(args.get("ttl_seconds", 3600))
            label = str(args.get("label", ""))
            minted = self.registry.key_store.mint_key(device, ttl, label=label)
            return _mcp_text(minted, is_error=False)

        if name in CROSS_DEVICE_TOOL_MAP:
            device = str(args.get("device", "")).strip()
            if not device:
                return _mcp_text(
                    {"error": "missing_device", "status": 400, "message": "device is required"},
                    is_error=True,
                )
            device_key = args.get("device_key")
            if not device_key and trusted_admin:
                device_key = self.registry.key_store._admin_key
            target_tool = CROSS_DEVICE_TOOL_MAP[name]
            result = self.registry.invoke_tool(
                device=device,
                device_key=str(device_key) if device_key is not None else None,
                tool=target_tool,
                arguments=args,
            )
            # Upstream mcp_http may already return an MCP CallToolResult dict.
            if isinstance(result, dict) and "content" in result and isinstance(result["content"], list):
                return {
                    "content": result["content"],
                    "isError": bool(result.get("isError", False)),
                }
            is_err = bool(isinstance(result, dict) and result.get("isError"))
            return _mcp_text(result, is_error=is_err)

        return _mcp_text(
            {"error": "unknown_tool", "status": 404, "message": f"Unknown tool: '{name}'"},
            is_error=True,
        )

    def handle_message(
        self,
        msg: dict[str, Any],
        *,
        trusted_admin: bool = False,
        public_base_url: str | None = None,
    ) -> dict[str, Any] | None:
        """Process one JSON-RPC 2.0 request/notification. Returns None for notifications."""
        method = msg.get("method", "")
        msg_id = msg.get("id")
        params = msg.get("params") or {}

        # Notifications have no id
        if msg_id is None and method.startswith("notifications/"):
            return None

        if method == "initialize":
            client_proto = str(params.get("protocolVersion") or PROTOCOL_VERSION)
            if client_proto in _SUPPORTED_PROTOCOLS or client_proto.startswith(("2025-", "2026-")):
                proto = client_proto
            else:
                proto = PROTOCOL_VERSION
            server_info: dict[str, Any] = {
                "name": "swarm-hub-mcp",
                "title": "Swarm Task Hub",
                "version": __version__,
            }
            if public_base_url:
                server_info["websiteUrl"] = public_base_url.rstrip("/")
            icons = _server_icons(public_base_url)
            if icons:
                server_info["icons"] = icons
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "protocolVersion": proto,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": server_info,
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

        if method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {"tools": TOOLS},
            }

        if method == "tools/call":
            tool_name = str(params.get("name", ""))
            tool_args = params.get("arguments") or {}
            res = self._handle_tool_call(tool_name, tool_args, trusted_admin=trusted_admin)
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": res,
            }

        if msg_id is None:
            return None

        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


def serve_stdio(registry: DeviceRegistry) -> int:
    """Run MCP JSON-RPC 2.0 over stdin/stdout (newline-delimited)."""
    server = HubMcpServer(registry)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            err = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            sys.stdout.write(json.dumps(err, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue

        resp = server.handle_message(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0
