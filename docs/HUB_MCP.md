# Unified Multi-Device Hub MCP (`swarm_hub`)

Zero-dependency (Python 3.11+ standard library only) unified MCP router that lets Gemini, ChatGPT, Codex, and Antigravity connect to **one** `@Hub` MCP endpoint and safely route tool calls across multiple devices — supporting both lightweight native `hubctl node` agents and existing HTTP MCP servers (such as Gemini Bridge).

## Architecture

```mermaid
flowchart LR
    C["AI Client<br/>Gemini / ChatGPT / Codex / Antigravity"] -->|Streamable HTTP /mcp<br/>or stdio| H["Hub MCP<br/>./hubctl serve-http | serve-stdio"]
    H --> K["KeyStore<br/>per-device key + minted TTL key<br/>+ optional admin_key"]
    K -->|POST /rpc + Bearer node_token| N1["mac-dev<br/>hubctl node (allowed_roots)"]
    K -->|POST /rpc + Bearer node_token| N2["linux-box<br/>hubctl node (allowed_roots)"]
    K -->|MCP HTTP Proxy| U1["win-gpu<br/>type=mcp_http (Gemini Bridge)"]
```

### Exposed MCP Tools

- `hub_list_devices`: Returns online devices, types, platforms, roots, and capability summaries (**never leaks any key or token**).
- `hub_mint_device_key(device, ttl_seconds, label?, admin_key?)`: Mints a short-lived task key scoped strictly to one device.
- Cross-device tools (all require `device` + `device_key`, unless Hub runs in local `--trusted` mode):
  - `hub_read_file`
  - `hub_write_file`
  - `hub_apply_patch`
  - `hub_list_directory`
  - `hub_search_files`
  - `hub_run_command`
  - `hub_git_read`
  - `hub_git_exec`

## Per-Device Key Isolation (防走错隔离)

Every cloud swarm task should receive **only** a single-device `device_key` (static or dynamically minted with a short TTL).

1. Each device has its own independent key (`device_key`) or minted short-lived task key (`dmk_...`).
2. Every cross-device call validates `device_key` against the target `device` using constant-time comparison (`hmac.compare_digest`).
3. Calling `device-b` with `device-a`'s key immediately fails with `isError: true`, `status: 403`, and `error: "device_key_mismatch"` — preventing misrouted cloud tasks from touching the wrong machine.
4. Expired minted keys fail with `device_key_expired` (`403`).
5. Optional `admin_key` (or local `--trusted` mode) lets the owner call all devices without friction in their primary interactive session and mint per-task keys.
6. Every native node also enforces `allowed_roots` on every path (blocking `..` traversal and symlink escapes with `path_out_of_bounds`) and a **sensitive path blacklist** (`sensitive_path_blocked`), even inside `allowed_roots`:
   - Restricted path components (case-insensitive): `.ssh`, `.gnupg`, `.cloudflared`, `Keychains`
   - Browser credentials/cookies: `Cookies`, `Login Data`, `cookies.sqlite`
   - Private key suffixes: `.pem`, `.key`
   - Secret env files: exact `.env`, `.env.local`, or `.hub-node-*.env`
   - Explicitly allowed templates: `.env.example`, `.env.sample`, `.env.template` (unless placed inside a restricted directory component)

## NAT-Friendly Pull Mode (`--mode pull`)

For devices behind NAT/firewalls (laptops, desktops, home GPUs) without inbound ports, run the node in outbound long-poll mode:

```bash
./hubctl node \
  --device mac-dev \
  --mode pull \
  --hub-url https://hub.example.com \
  --root /Users/you/Developer \
  --device-key "$DEVICE_KEY_MAC_DEV"
```

- The node maintains outbound `POST /rpc/poll` long-polls and sends tool results back via `POST /rpc/result`.
- Outbound Hub requests send `User-Agent: swarm-hub-node/0.5` to prevent Cloudflare Tunnel bot-protection (HTTP 403 / 1010) rejections that hit Python `urllib`'s default `User-Agent`.

## OAuth 2.1 + Persistence (`HUB_OAUTH_STATE_FILE`)

Enable the built-in OAuth 2.1 + PKCE (`S256`) + Dynamic Client Registration server for Gemini/ChatGPT connectors:

```bash
HUB_OAUTH_STATE_FILE=/path/to/oauth_state.json \
  ./hubctl serve-http --config devices.json --host 127.0.0.1 --port 8765 \
  --oauth --oauth-issuer https://hub.example.com
```

- Exposes `/.well-known/oauth-authorization-server`, `/.well-known/oauth-protected-resource/mcp` (RFC 9728), `/oauth/register`, `/oauth/authorize`, `/oauth/token`, and `/oauth/revoke`.
- Setting `HUB_OAUTH_STATE_FILE` persists registered clients and issued access/refresh tokens to disk (`0600` permissions) so Hub restarts do not force connectors to re-authorize.

## pi-agent Truncation Limits

To keep cloud context lean, `swarm_hub` enforces pi-agent-style truncation limits:

| Tool | Limit | Behavior on Overflow |
| --- | --- | --- |
| `hub_read_file` | 2000 lines / 50 KB (`51200` bytes) | Head-truncated with `start_line` / `offset` continuation footer |
| `hub_run_command` | 2000 lines / 50 KB (`51200` bytes) | Tail-truncated; full stdout/stderr saved to `/tmp/swarm-hub-cmd-*.log` |
| `hub_apply_patch` | 50 KB (`51200` bytes) diff | Head-truncated with omitted byte count |
| `hub_search_files` | `max_results=50` default (`200` max) | Head-truncated with omitted match count footer |

## Quick Start

### 1. Configure `devices.json`

Copy `devices.example.json` to `devices.json` and fill in environment variable references (`env:VAR_NAME`) or keys. Never commit `devices.json` containing real secrets.

### 2. Start the Hub

Streamable HTTP MCP (`/mcp`, `/health`, `/register`, `/mint-key`):

```bash
./hubctl serve-http --config devices.json --host 127.0.0.1 --port 8765
```

Or local stdio MCP (for Codex / Antigravity):

```bash
./hubctl serve-stdio --config devices.json --trusted
```

### 3. Onboard a Device (`hubctl node`)

Works cross-platform on macOS, Windows, and Linux:

```bash
./hubctl node \
  --device mac-dev \
  --hub-url http://127.0.0.1:8765 \
  --root /Users/you/Developer \
  --port 8771 \
  --device-key "$DEVICE_KEY_MAC_DEV"
```

The node automatically registers with `<hub-url>/register` on startup and sends periodic heartbeats.

### 4. Connect an Existing Gemini Bridge (`type=mcp_http`)

Add an entry in `devices.json` without changing your existing Gemini Bridge server:

```json
{
  "win-gpu": {
    "type": "mcp_http",
    "url": "https://win-gpu.tailnet.ts.net:8443/mcp",
    "device_key": "env:DEVICE_KEY_WIN_GPU",
    "bearer_token": "env:UPSTREAM_GEMINI_BRIDGE_WIN_TOKEN",
    "platform": "Windows",
    "tool_map": {
      "read_file": "read_file",
      "write_file": "write_file",
      "apply_patch": "apply_patch",
      "list_directory": "list_directory",
      "search_files": "search_files",
      "run_command": "run_command",
      "git_read": "git_read",
      "git_exec": "git_exec"
    }
  }
}
```

When a client calls `hub_read_file(device="win-gpu", device_key="...", path="...")`, the Hub validates `device_key`, strips `device`/`device_key`, and transparently proxies the JSON-RPC call over Streamable HTTP MCP (supporting both JSON and SSE responses).

### 5. Mint a Short-Lived Task Key

Via CLI:

```bash
./hubctl mint-key --hub-url http://127.0.0.1:8765 --device mac-dev --ttl 1800 --label task-123 --admin-key "$HUB_ADMIN_KEY"
```

Via MCP: call `hub_mint_device_key` with `device`, `ttl_seconds`, and `admin_key`.

## Running Tests

```bash
python3 -m unittest tests/test_hub_e2e.py tests/test_hub_v2_e2e.py tests/test_hub_pi_tools.py tests/test_hub_security.py -v
```
