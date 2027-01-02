<p align="center">
  <img src="docs/assets/logo.png" width="144" alt="Swarm Board 吉祥物 Logo" />
</p>

<h1 align="center">Swarm Board (v0.5)</h1>

<p align="center">
  <a href="README.md">English</a> | <strong>简体中文</strong>
</p>

零第三方依赖（仅 Python 3.11+ 标准库）的 **SQLite 多 Agent 协作看板（`WAL`）** + **统一多设备 Hub MCP（`hubctl`）** + **Gmail 云端任务派发器**，用来把多台设备上的 **Antigravity / Codex / Gemini CLI** 与云端 **Gemini Tasks** 串成一套协作网络。

> **说明：** 本项目为个人实验性自用工具（experimental self-hosted tool），用于日常多 Agent 协作编排，接口与默认配置可能会随需求调整。对外暴露 Hub 前请务必核对 `--root` 授权目录、设备级 Key 与 OAuth 状态持久化配置。

**不需要 Cloudflare 账号、不需要自备域名、也不需要 VPS。** 只需要 **1 台运行 Hub 的主机**暴露一个公网 HTTPS 入口，其余所有设备全部通过 `--mode pull` 主动长轮询连入，零入站端口、零隧道配置。

---

## 架构概览

```text
Gemini Tasks / 云端连接器
        │  HTTPS /mcp (OAuth 2.1 + PKCE)
        ▼
   [ 公网隧道 ]        <-- quick (trycloudflare) / ssh (localhost.run) / funnel (Tailscale) / 自有反代
        │
  hubctl serve-http    <-- 只需部署在 1 台主机上（可同时托管 swarm-board）
   ├── node laptop     <-- 主动长轮询 (--mode pull)，无需公网 IP 或开端口
   ├── node gpu-box    <-- 主动长轮询 (--mode pull)，无需公网 IP 或开端口
   └── node server     <-- 托管 swarm-board SQLite 看板
```

- **`swarm_hub`（`./hubctl`）**：把多台设备聚合到同一个 `@Swarm_Task_Hub` MCP 入口，内置设备级 Key 隔离、`allowed_roots` 目录越界防护、敏感路径黑名单、pi-agent 截断策略、OAuth 2.1 + PKCE（`S256`）+ DCR 持久化（`HUB_OAUTH_STATE_FILE`），以及可选的 `--tunnel`。
- **`swarm_board`（`./swarmctl`）**：共享 SQLite 看板（`tasks` / `workers` / `messages`），支持原子租约认领、`spawn`（发 `gemini@google.com`）与 `monitor`（`[SWARM-<LANE>]`）双模式邮件唤醒、**S2E（`Swarm2End`）审核闭环模式**、熔断器（`max_hops`、每小时唤醒上限）、配额统计，以及**内置 Antigravity 风格 Web 前端面板**（`/`、`/ui`、`/icon.png`）。

---

## 内置 Web 看板面板 & S2E（`Swarm2End`）

启动 `./swarmctl serve-http --host 0.0.0.0 --port 17630` 后，直接用浏览器打开 `http://<主机IP>:17630/`（或 `/ui`），零前端构建依赖：

| Hive 拓扑（`*-lead` 已合并至中心 Coordinator） | S2E 门禁评审抽屉 | Board 列表视图 |
| :---: | :---: | :---: |
| ![Hive 拓扑](docs/assets/demo-hive.png) | ![S2E 门禁抽屉](docs/assets/demo-s2e-drawer.png) | ![Board 列表](docs/assets/demo-board.png) |

*以上截图均基于 100% 脱敏 Mock 演示数据生成。*

- **极简三栏布局**：左侧房间切换器、中间 **Hive / Mentions 拓扑 + Board + Members**、右侧可滑出 **Lane / S2E 评审抽屉**与实时房间对话流。
- **一键操作**：直接网页派发云端/本地任务（`+ 派发任务`）、切换 **S2E（`Swarm2End`）审核模式**、重试唤醒、取消/归档任务，顶部实时展示 5h / 周配额与 1h 唤醒熔断条。
- **MCP 图标规范**：`swarm-board` 与 `swarm-hub` 均原生托管 `/icon.png` 与 `/favicon.ico`，并在 MCP `initialize` 中返回标准 `serverInfo.icons`。

---

## 一键交给本地 Agent 安装（推荐）

把下面这段话直接发给你的本地 Agent（Antigravity / Codex / Gemini CLI 等）：

> 克隆 `https://github.com/cjxh21/swarm-board` 并跑通全量测试（`python3 -m unittest tests/test_e2e.py tests/test_hub_e2e.py tests/test_hub_v2_e2e.py tests/test_hub_pi_tools.py tests/test_hub_security.py tests/test_hub_tunnel.py -v`）。执行 `./swarmctl init` 生成本地配置，检查本机是否有 `tailscale` 或 `cloudflared`；设置 `HUB_OAUTH_STATE_FILE=./data/oauth_state.json`，启动 `hubctl serve-http --host 127.0.0.1 --port 8765 --oauth --tunnel funnel`（如果没登录 Tailscale 则改用 `--tunnel auto`）。然后用 `--mode pull` 启动本机节点连到该公网地址，`--root` 只授权我指定的项目目录。不要在聊天里向我要密码或密钥；最后把打印出来的 `https://<...>/mcp` 地址和需要我手动操作的步骤列给我。

### Agent 完成后，你需要手动做的 4 步

1. **绑定 Gemini 连接器**：把终端打印的 `https://<...>/mcp` 填入 Gemini 自定义 MCP 连接器，在浏览器点一次 OAuth 授权。
2. **确认设备在线**：在 Gemini 里调用 `hub_list_devices`，看到你的电脑显示 `online` 即可直接读写文件和跑命令。
3. **（可选）开启 Gmail 云端派单**：
   - 在 Google 账号 → *安全性 → 应用专用密码* 生成 16 位密码，**你自己**填进 `.env`（`GMAIL_ADDRESS` / `GMAIL_APP_PASSWORD`）；
   - 在 Gemini 设置里开启 **Email with Gemini**（允许发邮件给 `gemini@google.com` 创建云端 Task）；
   - 设 `SWARM_WAKE_ENABLED=1`，启动 `./swarmctl serve-http --host 0.0.0.0 --port 17630`。
4. **（可选）配置固定工人**：在 Gemini 新建 1–3 个 Task 对话，按需粘贴 [`templates/gemini_task_workers.md`](templates/gemini_task_workers.md) 里的模板。

---

## 3 分钟手动上手（免 Cloudflare 账号）

### 1. 克隆与自检

```bash
git clone https://github.com/cjxh21/swarm-board.git
cd swarm-board
SWARM_SMTP_DRY_RUN=1 python3 -m unittest discover -s tests -v
```

### 2. 启动 Hub 并暴露公网 HTTPS 地址

按你的条件任选一种入口方案：

| 方案 | 参数 | 需要账号/域名？ | URL 是否固定？ | 适用场景 |
| --- | --- | --- | --- | --- |
| **Cloudflare Quick Tunnel** | `--tunnel quick` | 都不需要 | 否（重启会变） | 最快零注册体验 |
| **`localhost.run` (SSH)** | `--tunnel ssh` | 都不需要 | 否（重启会变） | 系统自带 `ssh` 零安装兜底 |
| **自动（`quick` → `ssh`）** | `--tunnel auto` | 都不需要 | 否（重启会变） | 推荐临时试用 |
| **Tailscale Funnel** | `--tunnel funnel` | 免费 Tailscale 账号，免域名 | **是（`*.ts.net`）** | **推荐开源用户长期免域名使用** |
| **自有反代 / Named Tunnel** | `--oauth-issuer https://hub.example.com` | 自有域名或 VPS | **是** | 长期生产自托管 |

一键启动（自动拉起隧道 + OAuth 2.1）：

```bash
HUB_OAUTH_STATE_FILE=./data/oauth_state.json \
  ./hubctl serve-http --host 127.0.0.1 --port 8765 --oauth --tunnel auto
```

如果你有免费 Tailscale 账号，推荐用固定域名模式（重启不用在 Gemini 重新授权）：

```bash
HUB_OAUTH_STATE_FILE=./data/oauth_state.json \
  ./hubctl serve-http --host 127.0.0.1 --port 8765 --oauth --tunnel funnel
```

把终端打印的 `https://<...>/mcp` 填入 Gemini 的 MCP 连接器即可完成绑定。

### 3. 接入其他设备（`--mode pull`）

在任何你想让 Gemini 操作的电脑（macOS / Linux / Windows）上运行：

```bash
./hubctl node \
  --device laptop \
  --mode pull \
  --hub-url https://<你的公网Hub地址> \
  --root /path/to/your/projects \
  --description "My laptop"
```

工作设备不需要安装 `cloudflared`、不需要域名、也不需要开放入站端口。如需启用单设备 Key 隔离，把 `devices.example.json` 复制为 `devices.json`（已 gitignore）并在启动节点时传入 `--device-key "$HUB_DEVICE_KEY"`，详见 [`docs/HUB_MCP.md`](docs/HUB_MCP.md)。

### 4. （可选）启动 `swarm-board` 多 Agent 看板

生成 `.env`、`devices.json` 与 `mcp_config.example.json`：

```bash
./swarmctl init
```

启动本地共享 HTTP MCP 服务（默认端口 `17630`）：

```bash
./swarmctl serve-http --host 0.0.0.0 --port 17630
```

> **多端分工建议**：本地 Agent（Antigravity / Codex / Gemini CLI）只需连本地 `swarm-board` HTTP MCP（`http://<局域网或Tailscale-IP>:17630/mcp`）；云端 Gemini Tasks 统一走 `@Swarm_Task_Hub` + `./swarmctl --json <subcmd>`（注意 `--json` 等全局参数放在子命令**之前**）。

客户端配置示例见 [`mcp_config.example.json`](mcp_config.example.json)，持久化 Worker 提示词模板见 [`templates/gemini_task_workers.md`](templates/gemini_task_workers.md)。

---

## 安全与稳定性默认项

- **单设备 Key 隔离**：通过 `./hubctl mint-key` 签发的短效任务 Key 仅绑定单台设备（`hmac.compare_digest` 校验），防止云端任务误操作别的机器。
- **根目录边界与敏感文件黑名单**：强制校验 `--root`（拦截 `..` 与符号链接逃逸），默认屏蔽 `.ssh`、`.gnupg`、`.cloudflared`、`Keychains`、浏览器 Cookies/登录库、`*.pem`/`*.key`、`.env`、`.env.local`、`.hub-node-*.env`（允许 `.env.example` 等模板）。
- **pi-agent 截断策略**：`hub_read_file`（2000 行 / 50 KB 头部截断）、`hub_run_command`（2000 行 / 50 KB 尾部截断，完整日志写入 `/tmp/swarm-hub-cmd-*.log`）、`hub_apply_patch`（50 KB diff）、`hub_search_files`（默认 50 / 上限 200 条）。
- **OAuth 状态持久化**：设置 `HUB_OAUTH_STATE_FILE`（`0600` 权限），Hub 重启后无需重新授权。
- **防死循环熔断**：看板内置 `max_hops=3` 与 `SWARM_MAX_WAKES_PER_HOUR` 限流。

---

## 延伸文档

- [`docs/HUB_MCP.md`](docs/HUB_MCP.md)：Hub 架构、`devices.json`、短效 Key 签发，以及如何挂载现有 `mcp_http` 服务（如 Gemini Bridge）。
- [`templates/gemini_task_workers.md`](templates/gemini_task_workers.md)：持久化 Gmail Monitor Worker 提示词模板。
- [`LICENSE`](LICENSE)：MIT 协议。
