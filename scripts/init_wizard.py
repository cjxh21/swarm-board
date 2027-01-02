#!/usr/bin/env python3
"""Interactive or non-interactive setup wizard for Swarm Board v0.5.

Generates:
  - .env                      (local secrets & runtime flags; gitignored)
  - devices.json              (device alias -> Gemini Bridge name mapping; gitignored)
  - mcp_config.example.json   (MCP client configuration for Antigravity / Codex / Gemini)
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _parse_aliases(raw: str | None) -> dict[str, str]:
    text = (raw or "").strip()
    if not text:
        return {
            "laptop": "Gemini Bridge Laptop",
            "server": "Gemini Bridge Server",
            "workstation": "Gemini Bridge Workstation",
        }
    if text.startswith("{"):
        data = json.loads(text)
        if not isinstance(data, dict):
            raise ValueError("JSON aliases must be an object mapping alias -> Bridge Name")
        return {str(k).strip().lower(): str(v).strip().lstrip("@") for k, v in data.items() if str(k).strip() and str(v).strip()}
    aliases: dict[str, str] = {}
    for item in text.split(","):
        part = item.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        key = k.strip().lower()
        val = v.strip().lstrip("@")
        if key and val:
            aliases[key] = val
    return aliases


def _prompt(label: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    try:
        val = input(f"{label}{suffix}: ").strip()
    except EOFError:
        return default
    return val or default


def _build_env_content(
    *,
    board_bridge: str,
    gmail_address: str,
    gmail_app_password: str,
    aliases: dict[str, str],
    wake_enabled: str,
    http_host: str,
    http_port: int,
    http_token: str,
    proxy: str,
) -> str:
    aliases_str = ",".join(f"{k}={v}" for k, v in aliases.items())
    lines = [
        "# Swarm Board v0.5 local configuration (never commit .env!)",
        "",
        "# Optional: override SQLite board location (defaults to ./data/board.sqlite3)",
        "# SWARM_BOARD_DB=/path/to/swarm-board/data/board.sqlite3",
        "",
        "# Gemini Bridge name hosting THIS swarm-board (used for cloud Gemini Task callbacks)",
        f"SWARM_BOARD_BRIDGE={board_bridge}",
        "# Optional override if cloud bridge sees a different path than local PROJECT_ROOT",
        "# SWARM_BOARD_DIR=/path/to/swarm-board",
        "",
        "# Optional dynamic bridge aliases (overrides devices.json if set).",
        "# Supports JSON object or comma-separated alias=Bridge Name pairs.",
        f"# SWARM_BRIDGE_ALIASES={aliases_str}",
        "# SWARM_DEVICES_FILE=/path/to/swarm-board/devices.json",
        "",
        "# Set to 1 to automatically send Gmail wakeups / spawns on cloud lanes",
        f"SWARM_WAKE_ENABLED={wake_enabled}",
        "",
        "# Which lanes trigger self-to-self Gmail Monitor wakeup (comma-separated)",
        "SWARM_WAKE_LANES=research,workspace,ops,deep",
        "",
        "# Your Gmail address & 16-char Google App Password (requires 2FA enabled)",
        f"GMAIL_ADDRESS={gmail_address}",
        f"GMAIL_APP_PASSWORD={gmail_app_password}",
        "",
        "# Optional HTTP CONNECT proxy override (auto-detects OS/env proxy; set 'direct' to bypass)",
        f"SWARM_SMTP_PROXY={proxy}" if proxy else "# SWARM_SMTP_PROXY=http://127.0.0.1:7890",
        "",
        "# Target address for dynamic cloud Task spawning (requires 'Email with Gemini' enabled)",
        "SWARM_GEMINI_EMAIL=gemini@google.com",
        "",
        "# Hard circuit breaker: max total wake/spawn emails per rolling 60 minutes",
        "SWARM_MAX_WAKES_PER_HOUR=20",
        "",
        "# Shared HTTP MCP server settings (for LAN / Tailscale deployment)",
        f"SWARM_HTTP_HOST={http_host}",
        f"SWARM_HTTP_PORT={http_port}",
        f"SWARM_HTTP_TOKEN={http_token}",
        "",
        "# Optional subject prefix overrides",
        "# SWARM_PREFIX_RESEARCH=[SWARM-RES]",
        "# SWARM_PREFIX_WORKSPACE=[SWARM-WS]",
        "# SWARM_PREFIX_OPS=[SWARM-OPS]",
        "# SWARM_PREFIX_DEEP=[SWARM-DEEP]",
        "",
        "# Optional: set to 1 for dry-run testing without touching Gmail SMTP",
        "# SWARM_SMTP_DRY_RUN=1",
        "",
    ]
    return "\n".join(lines)


def _build_devices_json(board_bridge: str, aliases: dict[str, str]) -> dict[str, Any]:
    return {
        "default_bridge": board_bridge,
        "aliases": aliases,
    }


def _build_mcp_config(
    *,
    repo_dir: Path,
    mode: str,
    server_url: str,
    http_token: str,
) -> dict[str, Any]:
    stdio_entry = {
        "command": "python3",
        "args": ["-m", "swarm_board.mcp_server"],
        "env": {
            "PYTHONPATH": str(repo_dir),
            "SWARM_WAKE_ENABLED": "1",
        },
    }
    http_entry: dict[str, Any] = {"serverUrl": server_url}
    if http_token:
        http_entry["headers"] = {"Authorization": f"Bearer {http_token}"}
    selected = http_entry if mode == "http" else stdio_entry

    return {
        "_comment": "Copy the relevant block into Antigravity (~/.gemini/config/mcp_config.json), Codex (~/.codex/config.toml), or Gemini CLI (~/.gemini/settings.json). Replace placeholders with your own paths/tokens.",
        "mcpServers": {
            "swarm-board": selected,
            "swarm-board-stdio-example": stdio_entry,
            "swarm-board-http-example": http_entry,
        },
        "codexTomlExample": {
            "stdio": f'[mcp_servers.swarm-board]\ncommand = "python3"\nargs = ["-m", "swarm_board.mcp_server"]\n[mcp_servers.swarm-board.env]\nPYTHONPATH = "{repo_dir}"\n',
            "http": (
                f'[mcp_servers.swarm-board]\nurl = "{server_url}"\n'
                + (f'bearer_token_env_var = "SWARM_HTTP_TOKEN"\n' if http_token else "")
            ),
        },
        "geminiCliExample": {
            "mcpServers": {
                "swarm-board": selected,
            }
        },
    }


def _write_if_allowed(path: Path, content: str, *, force: bool) -> str:
    if path.exists() and not force:
        return "skipped (exists; use --force to overwrite)"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return "written"


def run_init_wizard(
    *,
    output_dir: Path | None = None,
    non_interactive: bool = False,
    board_bridge: str | None = None,
    gmail_address: str | None = None,
    gmail_app_password: str | None = None,
    aliases_raw: str | None = None,
    mode: str | None = None,
    http_host: str | None = None,
    http_port: int | None = None,
    http_token: str | None = None,
    server_url: str | None = None,
    wake_enabled: str | None = None,
    proxy: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    target_dir = (output_dir or PROJECT_ROOT).resolve()

    if non_interactive:
        final_bridge = (board_bridge or "Gemini Bridge").strip()
        final_gmail = (gmail_address or "").strip()
        final_pwd = (gmail_app_password or "").strip()
        final_aliases = _parse_aliases(aliases_raw)
        final_mode = (mode or "stdio").strip().lower()
        final_host = (http_host or "0.0.0.0").strip()
        final_port = int(http_port if http_port is not None else 17630)
        final_token = (http_token or "").strip()
        final_url = (server_url or f"http://<your-tailscale-ip>:{final_port}/mcp").strip()
        final_wake = (wake_enabled if wake_enabled in {"0", "1"} else ("1" if final_gmail else "0"))
        final_proxy = (proxy or "").strip()
    else:
        print("Swarm Board v0.5 Setup Wizard")
        print("Press Enter to accept the default value in [brackets].\n")
        final_bridge = _prompt("Board Gemini Bridge name", board_bridge or "Gemini Bridge")
        final_aliases = _parse_aliases(
            _prompt(
                "Device aliases (alias=Bridge Name, comma-separated or JSON)",
                aliases_raw or "laptop=Gemini Bridge Laptop,server=Gemini Bridge Server",
            )
        )
        final_gmail = _prompt("Gmail address (optional for dry-run)", gmail_address or "")
        final_pwd = _prompt("Google 16-char App Password (optional)", gmail_app_password or "")
        default_wake = wake_enabled if wake_enabled in {"0", "1"} else ("1" if final_gmail and final_pwd else "0")
        final_wake = _prompt("Enable Gmail wakeups? (0 or 1)", default_wake)
        final_mode = _prompt("Primary MCP mode (stdio or http)", mode or "stdio").lower()
        if final_mode not in {"stdio", "http"}:
            final_mode = "stdio"
        final_host = _prompt("HTTP MCP bind host", http_host or "0.0.0.0")
        final_port = int(_prompt("HTTP MCP bind port", str(http_port if http_port is not None else 17630)))
        final_token = _prompt("HTTP MCP Bearer token (optional)", http_token or "")
        final_url = _prompt("HTTP MCP client URL", server_url or f"http://<your-tailscale-ip>:{final_port}/mcp")
        final_proxy = _prompt("HTTP CONNECT proxy URL (blank=auto, 'direct'=bypass)", proxy or "")

    env_path = target_dir / ".env"
    devices_path = target_dir / "devices.json"
    mcp_path = target_dir / "mcp_config.example.json"

    results = [
        {
            "path": str(env_path),
            "status": _write_if_allowed(
                env_path,
                _build_env_content(
                    board_bridge=final_bridge,
                    gmail_address=final_gmail,
                    gmail_app_password=final_pwd,
                    aliases=final_aliases,
                    wake_enabled=final_wake,
                    http_host=final_host,
                    http_port=final_port,
                    http_token=final_token,
                    proxy=final_proxy,
                ),
                force=force,
            ),
        },
        {
            "path": str(devices_path),
            "status": _write_if_allowed(
                devices_path,
                json.dumps(_build_devices_json(final_bridge, final_aliases), ensure_ascii=False, indent=2) + "\n",
                force=force,
            ),
        },
        {
            "path": str(mcp_path),
            "status": _write_if_allowed(
                mcp_path,
                json.dumps(
                    _build_mcp_config(
                        repo_dir=target_dir,
                        mode=final_mode,
                        server_url=final_url,
                        http_token=final_token,
                    ),
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                force=force,
            ),
        },
    ]

    return {
        "output_dir": str(target_dir),
        "mode": final_mode,
        "board_bridge": final_bridge,
        "aliases": final_aliases,
        "files": results,
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Swarm Board v0.5 setup wizard")
    p.add_argument("--non-interactive", action="store_true")
    p.add_argument("--output-dir", default=None)
    p.add_argument("--board-bridge", default=None)
    p.add_argument("--gmail", default=None)
    p.add_argument("--app-password", default=None)
    p.add_argument("--aliases", default=None)
    p.add_argument("--mode", choices=["stdio", "http"], default=None)
    p.add_argument("--http-host", default=None)
    p.add_argument("--http-port", type=int, default=None)
    p.add_argument("--http-token", default=None)
    p.add_argument("--server-url", default=None)
    p.add_argument("--wake-enabled", choices=["0", "1"], default=None)
    p.add_argument("--proxy", default=None)
    p.add_argument("--force", action="store_true")
    p.add_argument("--json", action="store_true")
    args = p.parse_args(argv)

    res = run_init_wizard(
        output_dir=Path(args.output_dir).expanduser().resolve() if args.output_dir else PROJECT_ROOT,
        non_interactive=args.non_interactive,
        board_bridge=args.board_bridge,
        gmail_address=args.gmail,
        gmail_app_password=args.app_password,
        aliases_raw=args.aliases,
        mode=args.mode,
        http_host=args.http_host,
        http_port=args.http_port,
        http_token=args.http_token,
        server_url=args.server_url,
        wake_enabled=args.wake_enabled,
        proxy=args.proxy,
        force=args.force,
    )
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(f"Generated {len(res['files'])} file(s) in {res['output_dir']}:")
        for item in res["files"]:
            print(f"  - {item['path']} ({item['status']})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
