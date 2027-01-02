<p align="center">
  <img src="docs/assets/logo.png" width="144" alt="Swarm Board Mascot Logo" />
</p>

<h1 align="center">Swarm Board (v0.5)</h1>

<p align="center">
  <strong>English</strong> | <a href="README.zh-CN.md">简体中文</a>
</p>

Zero-dependency (Python 3.11+ standard library only) **SQLite blackboard (`WAL`)** + **Unified Multi-Device Hub MCP (`hubctl`)** + **Gmail cloud task dispatcher** connecting your local **Antigravity / Codex / Gemini CLI** agents across multiple machines with cloud **Gemini Tasks**.

> **Status:** Experimental personal/self-hosted tool built for daily multi-agent workflows. Interfaces and defaults may evolve; review security settings (`--root`, per-device keys, OAuth persistence) before exposing a Hub publicly.

No Cloudflare account, domain, or VPS is required to get started. Only the **single Hub host** needs a public HTTPS URL; every other device connects outbound via NAT-friendly `--mode pull`.

---

## How It Works

```text
Gemini Tasks / Cloud Connectors
        │  HTTPS /mcp (OAuth 2.1 + PKCE)
        ▼
  [ Public Tunnel ]   <-- quick (trycloudflare) / ssh (localhost.run) / funnel (Tailscale) / own proxy
        │
  hubctl serve-http   <-- Runs on 1 host (with optional swarm-board SQLite MCP)
   ├── node laptop    <-- Outbound long-poll (--mode pull), zero open ports
   ├── node gpu-box   <-- Outbound long-poll (--mode pull), zero open ports
   └── node server    <-- Local or pull node hosting swarm-board
```

- **`swarm_hub` (`./hubctl`)**: Aggregates multiple machines behind one `@Swarm_Task_Hub` MCP endpoint with per-device key isolation, `allowed_roots`, sensitive-path blocking, pi-agent output truncation, built-in OAuth 2.1 + PKCE (`S256`) + DCR (`HUB_OAUTH_STATE_FILE` persistence), and optional `--tunnel`.
- **`swarm_board` (`./swarmctl`)**: Shared SQLite blackboard (`tasks`, `workers`, `messages`) with atomic leases, `spawn` (`gemini@google.com`) and persistent `monitor` (`[SWARM-<LANE>]`) Gmail wakeups, **S2E (`Swarm2End`) review-gate mode**, circuit breakers (`max_hops`, hourly wake cap), quota snapshots, and a **built-in Antigravity-style Web Dashboard** (`/`, `/ui`, `/icon.png`).

---

## Built-in Web Dashboard & S2E (`Swarm2End`)

Start `./swarmctl serve-http --host 0.0.0.0 --port 17630` and open `http://<host>:17630/` (or `/ui`) in your browser — zero frontend build step or external dependencies:

| Hive Topology (with `*-lead` merged into Coordinator) | S2E Review Gate Drawer | Board List View |
| :---: | :---: | :---: |
| ![Hive Topology](docs/assets/demo-hive.png) | ![S2E Gate Drawer](docs/assets/demo-s2e-drawer.png) | ![Board List](docs/assets/demo-board.png) |

*All screenshots above are captured from 100% synthetic mock data.*

- **3-Pane Antigravity Layout**: Room switcher on the left, **Hive / Mentions Graph + Board + Members** in the center, and slide-over **Lane / S2E Inspector Drawer** on the right with live Room Chat.
- **One-Click Actions**: Spawn cloud/local tasks (`+ 派发任务`), toggle **S2E (`Swarm2End`)** review-gate mode, retry wakeups, cancel or archive finished tasks, and monitor 5h / weekly / 1h-wake quota bars.
- **MCP Icons**: Both `swarm-board` and `swarm-hub` serve `/icon.png` + `/favicon.ico` and advertise `serverInfo.icons` in MCP `initialize`.

---

## Paste to Your Local Agent to Install

If you want your local coding Agent (Antigravity, Codex, Gemini CLI, etc.) to set this up for you, paste this prompt:

> Clone `https://github.com/cjxh21/swarm-board` and run the unit test suite (`python3 -m unittest tests/test_e2e.py tests/test_hub_e2e.py tests/test_hub_v2_e2e.py tests/test_hub_pi_tools.py tests/test_hub_security.py tests/test_hub_tunnel.py -v`). Then run `./swarmctl init` for local config, check whether `tailscale` or `cloudflared` is installed, and start `hubctl serve-http --host 127.0.0.1 --port 8765 --oauth --tunnel funnel` (if Tailscale isn't logged in, use `--tunnel auto`). Set `HUB_OAUTH_STATE_FILE=./data/oauth_state.json`. Start a `--mode pull` node for this machine pointing to the printed public Hub URL with only my chosen project folder as `--root`. Do NOT ask me for passwords or secrets in chat; finish by giving me the exact `https://<...>/mcp` URL and a short checklist of the manual clicks left for me.

### What You Do After the Agent Finishes

1. **Bind in Gemini**: Copy the printed `https://<...>/mcp` URL, add it as a custom MCP connector in Gemini, and complete the one-time OAuth authorization in your browser.
2. **Verify devices**: Ask Gemini to run `hub_list_devices` and confirm your laptop/server shows `online`.
3. **(Optional) Enable Gmail cloud dispatch**:
   - In Google Account → *Security → App passwords*, generate a 16-character App Password and put it in `.env` (`GMAIL_ADDRESS`, `GMAIL_APP_PASSWORD`) yourself.
   - In Gemini Settings, enable **Email with Gemini** so `spawn` emails to `gemini@google.com` create cloud Tasks.
   - Set `SWARM_WAKE_ENABLED=1` and start `./swarmctl serve-http --host 0.0.0.0 --port 17630`.
4. **(Optional) Add persistent workers**: Open 1–3 Gemini Task chats and paste prompts from [`templates/gemini_task_workers.md`](templates/gemini_task_workers.md).

---

## 3-Minute Quickstart (Manual)

### 1. Clone & Verify

```bash
git clone https://github.com/cjxh21/swarm-board.git
cd swarm-board
SWARM_SMTP_DRY_RUN=1 python3 -m unittest discover -s tests -v
```

### 2. Start the Hub with a Public HTTPS URL

Pick whichever tunnel option fits you:

| Option | Command Flag | Account / Domain? | Stable URL? | Best For |
| --- | --- | --- | --- | --- |
| **Cloudflare Quick Tunnel** | `--tunnel quick` | Neither | No (changes on restart) | Fastest zero-signup trial |
| **`localhost.run` (SSH)** | `--tunnel ssh` | Neither | No (changes on restart) | Zero-install fallback via system `ssh` |
| **Auto (`quick` → `ssh`)** | `--tunnel auto` | Neither | No (changes on restart) | Recommended for quick trials |
| **Tailscale Funnel** | `--tunnel funnel` | Free Tailscale account, no domain | **Yes (`*.ts.net`)** | **Recommended for long-term free use** |
| **Your own proxy / Named Tunnel** | `--oauth-issuer https://hub.example.com` | Own domain or VPS | **Yes** | Production self-hosting |

Example (starts Hub + OAuth 2.1 + automatic public HTTPS tunnel):

```bash
HUB_OAUTH_STATE_FILE=./data/oauth_state.json \
  ./hubctl serve-http --host 127.0.0.1 --port 8765 --oauth --tunnel auto
```

For a **stable** free URL using Tailscale Funnel (no re-pairing on restart):

```bash
HUB_OAUTH_STATE_FILE=./data/oauth_state.json \
  ./hubctl serve-http --host 127.0.0.1 --port 8765 --oauth --tunnel funnel
```

Copy the printed `https://<...>/mcp` URL and add it as an MCP connector in Gemini.

### 3. Connect Your Devices (`--mode pull`)

On each machine you want Gemini to access (macOS, Linux, or Windows), run:

```bash
./hubctl node \
  --device laptop \
  --mode pull \
  --hub-url https://<your-public-hub-url> \
  --root /path/to/your/projects \
  --description "My laptop"
```

No tunnel, domain, or inbound port is needed on worker devices. To restrict access with per-device keys, copy `devices.example.json` to `devices.json` (gitignored) and pass `--device-key "$HUB_DEVICE_KEY"` (see [`docs/HUB_MCP.md`](docs/HUB_MCP.md)).

### 4. (Optional) Start `swarm-board` for Multi-Agent Task Dispatch

Initialize `.env`, `devices.json`, and `mcp_config.example.json`:

```bash
./swarmctl init
```

Start the shared HTTP MCP server (default port `17630`):

```bash
./swarmctl serve-http --host 0.0.0.0 --port 17630
```

> Local agents (Antigravity, Codex, Gemini CLI) only need the local `swarm-board` HTTP MCP (`http://<lan-or-tailscale-ip>:17630/mcp`). Cloud Gemini Tasks use `@Swarm_Task_Hub` + `./swarmctl --json <subcmd>` (global flags like `--json` go **before** the subcommand).

See [`mcp_config.example.json`](mcp_config.example.json) for client configs and [`templates/gemini_task_workers.md`](templates/gemini_task_workers.md) for reusable Gemini Task worker prompts.

---

## Security Defaults

- **Per-device key isolation**: Short-lived minted task keys (`./hubctl mint-key`) are scoped strictly to a single device (`hmac.compare_digest` verification).
- **Root scoping & sensitive-path blacklist**: `hubctl node` enforces `--root` boundaries (blocking `..` and symlink escapes) and rejects access to `.ssh`, `.gnupg`, `.cloudflared`, `Keychains`, browser credential/cookie stores, `*.pem`/`*.key`, `.env`, `.env.local`, and `.hub-node-*.env` (templates like `.env.example` remain allowed).
- **pi-agent output truncation**: `hub_read_file` (2000 lines / 50 KB head), `hub_run_command` (2000 lines / 50 KB tail, full log saved to `/tmp/swarm-hub-cmd-*.log`), `hub_apply_patch` (50 KB diff), `hub_search_files` (default 50 / max 200 matches).
- **OAuth persistence**: Set `HUB_OAUTH_STATE_FILE` (`0600` permissions) so registered clients and tokens survive Hub restarts.
- **Circuit breakers**: `swarm-board` enforces `max_hops=3` and `SWARM_MAX_WAKES_PER_HOUR` to prevent runaway wakeup loops.

---

## Further Docs

- [`docs/HUB_MCP.md`](docs/HUB_MCP.md) — Hub architecture, `devices.json`, key minting, and connecting existing `mcp_http` servers (such as Gemini Bridge).
- [`templates/gemini_task_workers.md`](templates/gemini_task_workers.md) — Persistent Gmail monitor worker prompt templates.
- [`LICENSE`](LICENSE) — MIT License.
