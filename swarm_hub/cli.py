"""Command-line interface for `hubctl` / `python3 -m swarm_hub`."""

from __future__ import annotations

import argparse
import json
import os
import signal
import urllib.error
import urllib.request
from typing import Sequence

from .http_server import HubHttpServer
from .mcp_server import serve_stdio
from .node import DeviceNodeServer
from .registry import DeviceRegistry
from .tunnel import start_tunnel


def _load_registry(args: argparse.Namespace) -> DeviceRegistry:
    config_path = getattr(args, "config", None)
    admin_key = getattr(args, "admin_key", None) or os.environ.get("HUB_ADMIN_KEY")
    bearer_token = getattr(args, "bearer_token", None) or os.environ.get("HUB_BEARER_TOKEN")
    trusted_flag = True if getattr(args, "trusted", False) else None
    oauth_flag = True if getattr(args, "oauth", False) else None
    oauth_issuer = getattr(args, "oauth_issuer", None) or os.environ.get("HUB_OAUTH_ISSUER")

    if config_path:
        return DeviceRegistry.from_config_file(
            config_path,
            admin_key_override=admin_key,
            bearer_token_override=bearer_token,
            trusted_mode_override=trusted_flag,
            oauth_enabled_override=oauth_flag,
            oauth_issuer_override=oauth_issuer,
        )
    return DeviceRegistry(
        admin_key=admin_key,
        bearer_token=bearer_token,
        trusted_mode=bool(trusted_flag),
        oauth_enabled=bool(oauth_flag),
        oauth_issuer=oauth_issuer or "",
    )


def _cmd_serve_http(args: argparse.Namespace) -> int:
    tunnel_provider = getattr(args, "tunnel", "none") or "none"
    tunnel = None
    if tunnel_provider != "none":
        tunnel = start_tunnel(tunnel_provider, args.port)
        if not args.oauth_issuer and not os.environ.get("HUB_OAUTH_ISSUER"):
            args.oauth_issuer = tunnel.public_url

    registry = _load_registry(args)
    server = HubHttpServer(registry, host=args.host, port=args.port)
    print(
        f"[swarm-hub] Streamable HTTP MCP listening on {server.url}/mcp "
        f"(health: {server.url}/health, trusted={registry.key_store.trusted_mode}, oauth={server.oauth.enabled})",
        flush=True,
    )
    if tunnel is not None:
        print(
            f"[swarm-hub] Public HTTPS tunnel ({tunnel.provider}): {tunnel.public_url}/mcp",
            flush=True,
        )
        if tunnel.ephemeral:
            print(
                "[swarm-hub] Note: ephemeral tunnel URL changes on restart. "
                "Use --tunnel funnel (Tailscale) or a Named Tunnel for a stable URL.",
                flush=True,
            )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.stop()
    finally:
        if tunnel is not None:
            tunnel.stop()
    return 0


def _cmd_serve_stdio(args: argparse.Namespace) -> int:
    registry = _load_registry(args)
    return serve_stdio(registry)


def _cmd_node(args: argparse.Namespace) -> int:
    node = DeviceNodeServer(
        device_id=args.device,
        roots=args.root,
        mode=args.mode,
        host=args.host,
        port=args.port,
        hub_url=args.hub_url,
        advertise_url=args.advertise_url,
        device_key=args.device_key or os.environ.get("HUB_DEVICE_KEY"),
        register_token=args.register_token or os.environ.get("HUB_REGISTER_TOKEN"),
        description=args.description,
        heartbeat_interval=args.heartbeat_interval,
        poll_timeout=args.poll_timeout,
        heartbeat_file=args.heartbeat_file,
    )
    def _handle_sigterm(_signum: int, _frame: object) -> None:
        node.request_stop()
    signal.signal(signal.SIGTERM, _handle_sigterm)

    where = "outbound pull" if node.mode == "pull" else f"listening on {node.url}"
    print(
        f"[hub-node] device='{node.device_id}' ({where}) "
        f"roots={node.roots} hub={node.hub_url or '(none)'}",
        flush=True,
    )
    try:
        return int(node.serve_forever())
    except KeyboardInterrupt:
        node.stop()
    return 0


def _cmd_mint_key(args: argparse.Namespace) -> int:
    url = args.hub_url.rstrip("/") + "/mint-key"
    payload = {
        "device": args.device,
        "ttl_seconds": args.ttl,
        "label": args.label,
    }
    admin_key = args.admin_key or os.environ.get("HUB_ADMIN_KEY")
    headers = {"Content-Type": "application/json"}
    if admin_key:
        headers["X-Admin-Key"] = admin_key
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            print(resp.read().decode("utf-8"))
            return 0
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        print(body)
        return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hubctl",
        description="Unified Multi-Device Hub MCP (zero-dependency Python 3.11+)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_http = sub.add_parser("serve-http", help="Run Streamable HTTP MCP Hub server")
    p_http.add_argument("--config", help="Path to devices.json config file")
    p_http.add_argument("--host", default="127.0.0.1")
    p_http.add_argument("--port", type=int, default=8765)
    p_http.add_argument("--bearer-token", help="Optional Bearer token protecting /mcp")
    p_http.add_argument("--admin-key", help="Optional admin_key authorizing all devices and key minting")
    p_http.add_argument("--trusted", action="store_true", help="Allow omitting keys for local interactive sessions")
    p_http.add_argument("--oauth", action="store_true", help="Enable built-in OAuth 2.1 + PKCE S256 for Gemini/ChatGPT connectors")
    p_http.add_argument("--oauth-issuer", help="Public HTTPS issuer URL for OAuth metadata (e.g. https://hub.example.com)")
    p_http.add_argument(
        "--tunnel",
        choices=["none", "quick", "ssh", "funnel", "auto"],
        default="none",
        help="Optional public HTTPS tunnel without Cloudflare account/domain (quick=trycloudflare, ssh=localhost.run, funnel=Tailscale Funnel, auto=quick->ssh)",
    )
    p_http.set_defaults(func=_cmd_serve_http)

    p_stdio = sub.add_parser("serve-stdio", help="Run local stdio MCP Hub server")
    p_stdio.add_argument("--config", help="Path to devices.json config file")
    p_stdio.add_argument("--admin-key", help="Optional admin_key authorizing all devices and key minting")
    p_stdio.add_argument("--trusted", action="store_true", help="Allow omitting keys for local interactive sessions")
    p_stdio.set_defaults(func=_cmd_serve_stdio)

    p_node = sub.add_parser("node", help="Run lightweight cross-platform device node")
    p_node.add_argument("--device", required=True, help="Unique device ID, e.g. mac-studio or win-gpu")
    p_node.add_argument("--mode", choices=["push", "pull"], default="push", help="push=HTTP RPC server, pull=outbound NAT-traversal long-poll")
    p_node.add_argument("--hub-url", help="Hub base URL for auto-registration, e.g. http://127.0.0.1:8765")
    p_node.add_argument("--root", action="append", required=True, help="Allowed root directory (repeatable)")
    p_node.add_argument("--host", default="127.0.0.1")
    p_node.add_argument("--port", type=int, default=8771)
    p_node.add_argument("--advertise-url", help="Externally reachable URL advertised to Hub (push mode)")
    p_node.add_argument("--device-key", help="Per-device key (also used as node RPC/poll token)")
    p_node.add_argument("--register-token", help="Optional Hub register_token")
    p_node.add_argument("--description", default="", help="Human-readable device summary")
    p_node.add_argument("--heartbeat-interval", type=float, default=15.0)
    p_node.add_argument("--poll-timeout", type=float, default=10.0)
    p_node.add_argument("--heartbeat-file", help="Optional local JSON file updated on every healthy poll/register")
    p_node.set_defaults(func=_cmd_node)

    p_mint = sub.add_parser("mint-key", help="Mint a short-lived single-device task key via Hub HTTP API")
    p_mint.add_argument("--hub-url", required=True, help="Hub base URL")
    p_mint.add_argument("--device", required=True, help="Target device ID")
    p_mint.add_argument("--ttl", type=int, default=3600, help="TTL in seconds")
    p_mint.add_argument("--label", default="", help="Optional task/owner label")
    p_mint.add_argument("--admin-key", help="Hub admin_key")
    p_mint.set_defaults(func=_cmd_mint_key)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))
