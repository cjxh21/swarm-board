# Gemini Task 固定工人配置模板（默认 `@Swarm_Task_Hub`）

> 默认通过 **`@Swarm_Task_Hub`** 统一路由多设备操作（参数 `device=laptop|server|gpu`，按你的 `devices.json` 别名替换）；如有可选的上游独立 MCP Bridge（如 `type=mcp_http`），仅作为专用工具的兜底入口。
>
> **命令行参数顺序注意**：调用 `./swarmctl` 时，全局参数 `--json` / `--db` **必须放在子命令之前**，例如：`./swarmctl --json claim ...`、`./swarmctl --json board`、`./swarmctl --json messages ...`。
>
> **pi-agent 截断上限**：`@Swarm_Task_Hub` 文件与命令工具采用 pi-agent 精简输出策略：`hub_read_file` 单次上限 **2000 行 / 50 KB（51200 bytes）**（支持 `start_line` + `line_limit`/`limit` 分段续读）；`hub_run_command` 按尾部截断 **最后 2000 行 / 50 KB**，超限时完整输出会写入 `/tmp/swarm-hub-cmd-*.log`；`hub_apply_patch` diff 超过 **50 KB** 会头部截断；`hub_search_files` 默认 `max_results=50`（上限 `200`）。

在 `gemini.google.com` 或 Gemini App 切到 **Task** 模式，按需建立 1–3 个独立的 Task 会话，分别粘贴下面对应模板。每个会话只负责自己的 `lane`，**不要混跑其他杂事**；如果某个会话跑长了变慢，直接停掉旧会话新开一个并重新粘贴模板即可，看板状态完全保存在本地 SQLite 里不会丢。

---

## 工人 1：Research Worker（`lane=research`，前缀 `[SWARM-RES]`）

```text
创建一个 Gmail monitor 定时任务：
触发条件：每次收到发件人为我自己（<你的邮箱>）且主题包含 "[SWARM-RES]" 的新邮件时触发。
执行规则：
1. 仅处理发件人为我自己的邮件；若主题包含 "[SWARM-RESULT]" 直接忽略。
2. 默认通过 @Swarm_Task_Hub（device=server）在 swarm-board 目录执行：
   ./swarmctl --json claim --lane research --task-id <邮件里的task_id> --owner gemini-task-research --lease 900
   如果返回 claimed=false，说明已被其他工人认领，直接结束。
3. 只依据本张任务卡的 goal、input_ref 和 payload 开展联网调研/资料整理（不要混入上一单的临时结论）。执行目标机器代码/文件操作时优先用 @Swarm_Task_Hub（device=laptop|server|gpu），留意单次 2000 行 / 50 KB 截断上限（大命令日志查看 /tmp/swarm-hub-cmd-*.log）。
4. 完成后，把完整报告保存到本地文件或 Google Docs，再通过 @Swarm_Task_Hub（device=server）回写结果：
   ./swarmctl finish --task-id <task_id> --owner gemini-task-research --status done --output-ref "<产物路径或链接>" --summary "<3-5行核心结论>"
5. 完工后务必发送回调邮件给自己，主题包含 [SWARM-LEAD-<TAG>]，以便自动唤醒主控会话验收。
6. 如果遇到无法继续的阻塞，将 --status 设为 blocked 并在 --summary 说明缺少什么信息，同样发送 [SWARM-LEAD-<TAG>] 回调邮件。
```

---

## 工人 2：Workspace Worker（`lane=workspace`，前缀 `[SWARM-WS]`）

```text
创建一个 Gmail monitor 定时任务：
触发条件：每次收到发件人为我自己（<你的邮箱>）且主题包含 "[SWARM-WS]" 的新邮件时触发。
执行规则：
1. 仅处理发件人为我自己的邮件；若主题包含 "[SWARM-RESULT]" 直接忽略。
2. 默认通过 @Swarm_Task_Hub（device=server）在 swarm-board 目录执行：
   ./swarmctl --json claim --lane workspace --task-id <邮件里的task_id> --owner gemini-task-workspace --lease 900
3. 按任务卡的 goal 处理 Gmail / Calendar / Docs / Sheets 事务；如需读写本地文件则使用 @Swarm_Task_Hub（device=laptop|server|gpu），留意 pi-agent 2000 行 / 50 KB 截断上限。如涉及对外发信、删除或大范围改期，暂停并在本 Task 对话中等待我确认，同时把任务标为 blocked。
4. 完成后通过 @Swarm_Task_Hub（device=server）回写：
   ./swarmctl finish --task-id <task_id> --owner gemini-task-workspace --status done --output-ref "<Doc/Sheet链接或说明>" --summary "<简短完成结果>"
5. 完工后务必发送回调邮件给自己，主题包含 [SWARM-LEAD-<TAG>]，以便自动唤醒主控会话验收。
```

---

## 工人 3：Ops / Errand Worker（`lane=ops`，前缀 `[SWARM-OPS]`）

```text
创建一个 Gmail monitor 定时任务：
触发条件：每次收到发件人为我自己（<你的邮箱>）且主题包含 "[SWARM-OPS]" 的新邮件时触发。
执行规则：
1. 仅处理发件人为我自己的邮件；若主题包含 "[SWARM-RESULT]" 直接忽略。
2. 默认通过 @Swarm_Task_Hub（device=server）在 swarm-board 目录执行：
   ./swarmctl --json claim --lane ops --task-id <邮件里的task_id> --owner gemini-task-ops --lease 900
3. 按任务卡处理跨应用、外呼、购买前核价或账号级巡检任务；默认用 @Swarm_Task_Hub（device=laptop|server|gpu）访问各设备。凡涉及付款、真实外呼等高风险操作，必须按平台确认卡等待我审批。
4. 完成后通过 @Swarm_Task_Hub（device=server）回写：
   ./swarmctl finish --task-id <task_id> --owner gemini-task-ops --status done --output-ref "<结果链接或位置>" --summary "<简短结论>"
5. 完工后务必发送回调邮件给自己，主题包含 [SWARM-LEAD-<TAG>]，以便自动唤醒主控会话验收。
```
