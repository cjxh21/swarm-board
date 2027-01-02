"""Compliant Gmail SMTP dispatcher:
- mode='spawn'   -> sends to gemini@google.com to dynamically create a new cloud Gemini Task
- mode='monitor' -> sends self-to-self with [SWARM-<LANE>] prefix to wake a persistent Gmail Monitor
Includes hard hop-count and per-hour rate-limit circuit breakers.
"""

from __future__ import annotations

import json
import os
import smtplib
import socket
import ssl
import time
import urllib.parse
import urllib.request
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from .db import PROJECT_ROOT, SwarmBoard

DEFAULT_PREFIX_MAP = {
    "research": "[SWARM-RES]",
    "workspace": "[SWARM-WS]",
    "ops": "[SWARM-OPS]",
    "deep": "[SWARM-DEEP]",
}
DEFAULT_WAKE_LANES = {"research", "workspace", "ops", "deep"}
DEFAULT_GEMINI_EMAIL = "gemini@google.com"
DEFAULT_MAX_WAKES_PER_HOUR = 20
DEFAULT_BOARD_BRIDGE = "Swarm_Task_Hub"


def _parse_bridge_aliases_env(raw: str) -> dict[str, str]:
    text = raw.strip()
    if not text:
        return {}
    aliases: dict[str, str] = {}
    if text.startswith("{"):
        try:
            data = json.loads(text)
            if isinstance(data, dict):
                for k, v in data.items():
                    key = str(k).strip().lower()
                    val = str(v).strip()
                    if val.startswith("@"):
                        val = val[1:].strip()
                    if key and val:
                        aliases[key] = val
                return aliases
        except json.JSONDecodeError:
            pass
    for item in text.split(","):
        part = item.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        key = k.strip().lower()
        val = v.strip()
        if val.startswith("@"):
            val = val[1:].strip()
        if key and val:
            aliases[key] = val
    return aliases


def _load_devices_json(devices_path: Path | None = None) -> tuple[dict[str, str], str]:
    raw_path = os.environ.get("SWARM_DEVICES_FILE", "").strip()
    path = devices_path or (Path(raw_path).expanduser() if raw_path else (PROJECT_ROOT / "devices.json"))
    if not path.is_file():
        return ({}, "")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ({}, "")
    if not isinstance(data, dict):
        return ({}, "")

    default_bridge = ""
    source = data
    if isinstance(data.get("aliases"), dict):
        source = data["aliases"]
        db_val = data.get("default_bridge")
        if isinstance(db_val, str) and db_val.strip():
            default_bridge = db_val.strip()
            if default_bridge.startswith("@"):
                default_bridge = default_bridge[1:].strip()

    aliases: dict[str, str] = {}
    for k, v in source.items():
        if not isinstance(v, str):
            continue
        key = str(k).strip().lower()
        val = v.strip()
        if val.startswith("@"):
            val = val[1:].strip()
        if key and val:
            aliases[key] = val
    return (aliases, default_bridge)


def load_bridge_aliases(devices_path: Path | None = None) -> dict[str, str]:
    aliases, _ = _load_devices_json(devices_path)
    env_raw = os.environ.get("SWARM_BRIDGE_ALIASES", "")
    if env_raw.strip():
        aliases.update(_parse_bridge_aliases_env(env_raw))
    return aliases


def normalize_bridge_name(raw: str | None) -> str:
    val = (raw or "").strip()
    if not val:
        return ""
    if val.startswith("@"):
        val = val[1:].strip()
    aliases = load_bridge_aliases()
    return aliases.get(val.lower(), val)


def board_bridge_name() -> str:
    raw = os.environ.get("SWARM_BOARD_BRIDGE") or os.environ.get("SWARM_BRIDGE_NAME") or ""
    if raw.strip():
        return normalize_bridge_name(raw) or DEFAULT_BOARD_BRIDGE
    _, default_from_file = _load_devices_json()
    if default_from_file:
        return normalize_bridge_name(default_from_file) or DEFAULT_BOARD_BRIDGE
    return DEFAULT_BOARD_BRIDGE


def board_dir_str() -> str:
    return os.environ.get("SWARM_BOARD_DIR", "").strip() or str(PROJECT_ROOT)


def load_dotenv(env_path: Path | None = None) -> None:
    path = env_path or (PROJECT_ROOT / ".env")
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


def lane_prefix(lane: str) -> str:
    lane_clean = lane.strip().lower()
    env_override = os.environ.get(f"SWARM_PREFIX_{lane_clean.upper().replace('-', '_')}", "").strip()
    if env_override:
        return env_override
    return DEFAULT_PREFIX_MAP.get(lane_clean, f"[SWARM-{lane_clean.upper()}]")


def configured_wake_lanes() -> set[str]:
    raw = os.environ.get("SWARM_WAKE_LANES", "").strip()
    if not raw:
        return set(DEFAULT_WAKE_LANES)
    return {item.strip().lower() for item in raw.split(",") if item.strip()}


def max_wakes_per_hour() -> int:
    raw = os.environ.get("SWARM_MAX_WAKES_PER_HOUR", "").strip()
    try:
        return max(1, int(raw)) if raw else DEFAULT_MAX_WAKES_PER_HOUR
    except ValueError:
        return DEFAULT_MAX_WAKES_PER_HOUR


def _resolve_http_proxy() -> tuple[str, int] | None:
    """Resolve an HTTP CONNECT proxy from SWARM_SMTP_PROXY, env vars, or OS system proxy."""
    explicit = os.environ.get("SWARM_SMTP_PROXY", "").strip()
    if explicit.lower() in {"none", "off", "direct", "0"}:
        return None
    candidates: list[str] = []
    if explicit:
        candidates.append(explicit)
    for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        val = os.environ.get(key, "").strip()
        if val:
            candidates.append(val)
    try:
        sys_proxies = urllib.request.getproxies()
        for key in ("https", "http"):
            val = sys_proxies.get(key, "").strip()
            if val:
                candidates.append(val)
    except Exception:
        pass

    for raw in candidates:
        url = raw if "://" in raw else f"http://{raw}"
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme in {"http", "https"} and parsed.hostname and parsed.port:
            return (parsed.hostname, int(parsed.port))
    return None


def _connect_via_http_proxy(
    proxy_host: str,
    proxy_port: int,
    target_host: str,
    target_port: int,
    timeout: float,
) -> socket.socket:
    sock = socket.create_connection((proxy_host, proxy_port), timeout=timeout)
    try:
        req = (
            f"CONNECT {target_host}:{target_port} HTTP/1.1\r\n"
            f"Host: {target_host}:{target_port}\r\n"
            f"Proxy-Connection: Keep-Alive\r\n\r\n"
        ).encode("ascii")
        sock.sendall(req)
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise OSError("HTTP proxy closed connection during CONNECT")
            buf += chunk
            if len(buf) > 16384:
                raise OSError("HTTP proxy CONNECT response header too large")
        status_line = buf.split(b"\r\n", 1)[0].decode("latin1", "replace")
        parts = status_line.split(" ", 2)
        if len(parts) < 2 or not parts[1].startswith("200"):
            raise OSError(f"HTTP proxy CONNECT failed: {status_line}")
        return sock
    except Exception:
        sock.close()
        raise


class _ProxiedSMTPSSL(smtplib.SMTP_SSL):
    def __init__(
        self,
        host: str,
        port: int,
        *,
        timeout: float,
        proxy: tuple[str, int],
        context: ssl.SSLContext | None = None,
    ) -> None:
        self._proxy = proxy
        super().__init__(host=host, port=port, timeout=timeout, context=context or ssl.create_default_context())

    def _get_socket(self, host: str, port: int, timeout: float) -> socket.socket:
        raw = _connect_via_http_proxy(self._proxy[0], self._proxy[1], host, port, timeout)
        return self.context.wrap_socket(raw, server_hostname=host)


class _ProxiedSMTP(smtplib.SMTP):
    def __init__(self, host: str, port: int, *, timeout: float, proxy: tuple[str, int]) -> None:
        self._proxy = proxy
        super().__init__(host=host, port=port, timeout=timeout)

    def _get_socket(self, host: str, port: int, timeout: float) -> socket.socket:
        return _connect_via_http_proxy(self._proxy[0], self._proxy[1], host, port, timeout)


def _deliver_email(
    board: SwarmBoard,
    msg: EmailMessage,
    *,
    mode: str,
    task_id: str = "",
    room: str = "",
) -> tuple[str, str]:
    limit = max_wakes_per_hour()
    recent = board.count_recent_wakes(3600)
    if recent >= limit:
        return ("blocked", f"hourly wake limit reached ({recent}/{limit})")

    dry_run = os.environ.get("SWARM_SMTP_DRY_RUN", "0").strip().lower() in {"1", "true", "yes", "on"}
    addr = os.environ.get("GMAIL_ADDRESS", "").strip()
    pwd = os.environ.get("GMAIL_APP_PASSWORD", "").strip()

    if dry_run:
        record = {
            "mode": mode,
            "from": msg["From"],
            "to": msg["To"],
            "subject": msg["Subject"],
            "body": msg.get_content(),
        }
        dry_log = os.environ.get("SWARM_SMTP_DRY_RUN_LOG", "").strip()
        if dry_log:
            log_path = Path(dry_log).expanduser().resolve()
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        board.log_wake(mode=mode, recipient=msg["To"], subject=msg["Subject"], task_id=task_id, room=room)
        return ("sent", f"dry-run ({mode}) to={msg['To']} subject={msg['Subject']}")

    if not addr or not pwd:
        return ("skipped", "GMAIL_ADDRESS or GMAIL_APP_PASSWORD not configured")

    smtp_host = os.environ.get("SWARM_SMTP_HOST", "smtp.gmail.com").strip()
    smtp_port = int(os.environ.get("SWARM_SMTP_PORT", "465").strip())
    timeout = float(os.environ.get("SWARM_SMTP_TIMEOUT", "20").strip() or "20")
    max_attempts = max(1, int(os.environ.get("SWARM_SMTP_RETRIES", "3").strip() or "3"))
    base_delay = float(os.environ.get("SWARM_SMTP_RETRY_DELAY", "2").strip() or "2")
    proxy = _resolve_http_proxy()

    # Build attempt plan: alternate 465 (SSL) and 587 (STARTTLS)
    plan: list[tuple[str, int]] = []
    primary_proto = "starttls" if smtp_port == 587 else "ssl"
    fallback_proto, fallback_port = ("ssl", 465) if primary_proto == "starttls" else ("starttls", 587)
    for idx in range(max_attempts):
        if idx % 2 == 0:
            plan.append((primary_proto, smtp_port))
        else:
            plan.append((fallback_proto, fallback_port))

    via_label = f"proxy={proxy[0]}:{proxy[1]}" if proxy else "direct"
    errors: list[str] = []
    for idx, (proto, port) in enumerate(plan, start=1):
        try:
            if proto == "ssl":
                ctx = ssl.create_default_context()
                server_cm = (
                    _ProxiedSMTPSSL(smtp_host, port, timeout=timeout, proxy=proxy, context=ctx)
                    if proxy
                    else smtplib.SMTP_SSL(smtp_host, port, timeout=timeout, context=ctx)
                )
                with server_cm as server:
                    server.login(addr, pwd)
                    server.send_message(msg)
            else:
                server_cm = (
                    _ProxiedSMTP(smtp_host, port, timeout=timeout, proxy=proxy)
                    if proxy
                    else smtplib.SMTP(smtp_host, port, timeout=timeout)
                )
                with server_cm as server:
                    server.ehlo()
                    server.starttls(context=ssl.create_default_context())
                    server.ehlo()
                    server.login(addr, pwd)
                    server.send_message(msg)
            board.log_wake(mode=mode, recipient=msg["To"], subject=msg["Subject"], task_id=task_id, room=room)
            return ("sent", f"smtp ({mode}, {proto}:{port}, {via_label}, attempt={idx}) to={msg['To']} subject={msg['Subject']}")
        except Exception as exc:
            errors.append(f"#{idx}({proto}:{port},{via_label}) {type(exc).__name__}: {exc}")
            if idx < len(plan) and base_delay > 0:
                time.sleep(base_delay * idx)

    return ("error", f"after {len(plan)} attempts: " + "; ".join(errors))


def build_monitor_email(task: dict[str, Any], addr: str) -> EmailMessage:
    prefix = lane_prefix(task["lane"])
    tid = task["task_id"]
    title = task["title"]
    room = task.get("room") or tid
    b_bridge = board_bridge_name()
    b_dir = board_dir_str()
    exec_bridge = normalize_bridge_name(task.get("target_bridge"))

    msg = EmailMessage()
    msg["From"] = addr
    msg["To"] = addr
    msg["Subject"] = f"{prefix} {tid} - {title[:60]}"
    body_lines = [
        f"task_id: {tid}",
        f"lane: {task['lane']}",
        f"project: {task.get('project') or '-'}",
        f"room: {room}",
        f"board_bridge: @{b_bridge}",
        f"target_bridge: @{exec_bridge or b_bridge}",
        f"title: {title}",
        f"goal: {task['goal']}",
    ]
    if task.get("input_ref"):
        body_lines.append(f"input_ref: {task['input_ref']}")
    if task.get("payload"):
        body_lines.append("")
        body_lines.append("payload:")
        body_lines.append(str(task["payload"]))
    exec_hint = (
        f"3. 执行设备：请通过 @{exec_bridge} 完成目标机器上的具体操作；中间留言与回写看板仍通过 @{b_bridge} 完成。"
        if exec_bridge and exec_bridge != b_bridge
        else "3. 按 goal、input_ref 和 payload 完成任务，必要时用 ./swarmctl post 回传中间消息。"
    )
    body_lines.extend(
        [
            "",
            "worker_instructions:",
            f"1. 先从自身沙盒路径 /working_dir/c_<hex> 提取 <hex>，通过 @{b_bridge} 在 {b_dir} 执行: ./swarmctl claim --lane {task['lane']} --task-id {tid} --owner gemini-task-{task['lane']} --lease 900 --session-url 'https://gemini.google.com/app/<hex>' --json",
            f"2. 可先读房间上下文: ./swarmctl messages --room {room} --json",
            exec_hint,
            f"4. 完成后通过 @{b_bridge} 在 {b_dir} 回写: ./swarmctl finish --task-id {tid} --owner gemini-task-{task['lane']} --status done --session-url 'https://gemini.google.com/app/<hex>' --output-ref '<path_or_url>' --summary '<3-5行核心结论>'",
        ]
    )
    msg.set_content("\n".join(body_lines) + "\n")
    return msg


def build_spawn_email(
    task: dict[str, Any],
    sender_addr: str,
    *,
    persistent: bool = False,
    worker_id: str | None = None,
    worker_prompt: str = "",
) -> EmailMessage:
    gemini_addr = os.environ.get("SWARM_GEMINI_EMAIL", DEFAULT_GEMINI_EMAIL).strip() or DEFAULT_GEMINI_EMAIL
    lane = task["lane"]
    tid = task["task_id"]
    room = task.get("room") or tid
    prefix = lane_prefix(lane)
    owner = worker_id or f"gemini-spawn-{lane}"
    b_bridge = board_bridge_name()
    b_dir = board_dir_str()
    exec_bridge = normalize_bridge_name(task.get("target_bridge"))

    hop = int(task.get("hop_count") or 0)
    max_hops = int(task.get("max_hops") or 3)
    parent_tid = (task.get("parent_task_id") or "").strip()
    is_worker = hop >= 1 or bool(parent_tid)

    msg = EmailMessage()
    msg["From"] = sender_addr
    msg["To"] = gemini_addr
    if is_worker:
        level = max(1, hop)
        msg["Subject"] = f"Swarm Worker L{level} [{lane}] {tid} - {task['title'][:50]}"
        lines = [
            f"你现在是云端叶子 Worker（层级 L{level}，lane={lane}，task_id={tid}，room={room}，parent={parent_tid or '-'}）。",
            "【层级规则】你已经是子 Agent，严禁再创建/派生任何子 Agent；只负责完成本任务、回写看板并向主控汇报。",
        ]
    else:
        lines = [
            f"你现在是主控 Lead 会话（层级 L0，lane={lane}，task_id={tid}，room={room}），可按需拆分并派生子 Agent（最大层级上限 max_hops={max_hops}）。",
            "【Lead 寿命与交接】Lead 会话最长存活 24 小时；收到 [ROTATE-HANDOFF] 或阶段完成后，必须先把用户全部需求、踩坑规范与必用 Skill 落盘（project.yaml / HANDOFF.md / Skill），再轮换新 Lead。",
        ]
        if is_s2e_mode(task):
            msg["Subject"] = f"Swarm2End Lead [{lane}] {tid} - {task['title'][:50]}"
            lines.append(
                "【S2E / Goal 模式】需求已明确，不达到目标不罢休。"
                "多阶段任务必须一次把全部阶段子卡挂在父任务下（后续阶段先保持 todo，前序完成后再唤醒），切勿只派 Stage 1 导致阶段一完工就过早触发全片终审。"
                "每当所有子任务停下来时，看板会自动派生一个**一次性独立评审 Agent（one-shot reviewer，用完即销毁）**对整体成果打分；"
                "严禁直接给评审 Agent 发消息（服务端已硬拦截）。"
                "若评审判定 PASS，会用大白话（in plain）向用户收尾汇报；若判定 REJECT，会唤醒你继续返工直到达标。"
            )
        else:
            msg["Subject"] = f"Swarm Lead [{lane}] {tid} - {task['title'][:50]}"
    if task.get("project"):
        lines.append(f"关联项目：{task['project']}")
    if exec_bridge and exec_bridge != b_bridge:
        lines.append(f"执行目标设备：请通过 @{exec_bridge} 在目标机器上执行具体操作；看板领卡、留言与回写统一通过 @{b_bridge} 完成。")
    else:
        lines.append(f"执行工具：请通过 @{b_bridge} 在 {b_dir} 及目标设备上执行操作（勿在云端沙盒直接 curl 内网地址）。")
    if worker_prompt.strip():
        lines.append(f"\n角色与规则：\n{worker_prompt.strip()}")

    lines.append(f"\n本次任务目标：\n{task['goal']}")
    if task.get("input_ref"):
        lines.append(f"输入参考：{task['input_ref']}")
    if task.get("payload"):
        lines.append(f"补充上下文：\n{task['payload']}")

    lines.append(f"\n请严格按以下步骤通过 @{b_bridge} （看板目录 {b_dir}）执行：")
    step = 1
    if persistent and worker_id:
        lines.append(
            f"{step}. 先在本会话内创建一个 Gmail monitor 定时任务（名称 swarm-{lane}）："
            f"触发条件为发件人是我自己（{sender_addr}）且主题包含 \"{prefix}\"；"
            f"每次触发后，通过 @{b_bridge} 在 {b_dir} 认领 lane={lane} 的任务卡或读取 room={room} 留言并回写结果。"
            f"创建后先从自身沙盒路径 /working_dir/c_<hex> 提取 <hex> 并执行：./swarmctl worker-status --worker-id {worker_id} --status active --session-url 'https://gemini.google.com/app/<hex>'"
        )
        step += 1
    elif worker_id:
        lines.append(
            f"{step}. 开始前先从自身沙盒路径 /working_dir/c_<hex> 提取 <hex> 并上报会话直达链接（供看板抽屉显示跳转按钮）：./swarmctl worker-status --worker-id {worker_id} --status active --session-url 'https://gemini.google.com/app/<hex>'"
        )
        step += 1

    lines.extend(
        [
            f"{step}. 认领任务卡（同步绑定会话链接）：./swarmctl claim --lane {lane} --task-id {tid} --owner {owner} --lease 900 --session-url 'https://gemini.google.com/app/<hex>' --json（若 claimed=false 则直接结束）。",
            f"{step + 1}. 如需查看历史协作消息：./swarmctl messages --room {room} --json；如需给本地或其他 Agent 留言：./swarmctl post --room {room} --sender {owner} --body '...'。",
            f"{step + 2}. 完成本次任务目标后，务必回写看板：./swarmctl finish --task-id {tid} --owner {owner} --status done --session-url 'https://gemini.google.com/app/<hex>' --output-ref '<产物路径或链接>' --summary '<3-5行核心结论>'。",
        ]
    )
    msg.set_content("\n".join(lines) + "\n")
    return msg


def maybe_wake_task(
    board: SwarmBoard,
    task: dict[str, Any],
    *,
    force_wake: bool | None = None,
    wake_mode: str | None = None,
    persistent: bool = False,
    worker_id: str | None = None,
    worker_prompt: str = "",
) -> tuple[str, str]:
    load_dotenv()

    mode = (wake_mode or task.get("wake_mode") or "monitor").strip().lower()
    if force_wake is False or mode == "none":
        return ("skipped", "wake disabled")

    hop = int(task.get("hop_count") or 0)
    max_hops = int(task.get("max_hops") or 3)
    if hop >= max_hops:
        return ("blocked", f"max_hops exceeded ({hop}/{max_hops})")

    enabled = os.environ.get("SWARM_WAKE_ENABLED", "0").strip().lower() in {"1", "true", "yes", "on"}
    if force_wake is not True and not enabled:
        return ("skipped", "SWARM_WAKE_ENABLED is off")

    lane = task["lane"].strip().lower()
    if mode == "monitor" and force_wake is not True and lane not in configured_wake_lanes():
        # Also allow any lane that has an active registered cloud worker
        active_workers = board.list_workers(lane=lane, status="active")
        if not active_workers:
            return ("skipped", f"lane '{lane}' not in SWARM_WAKE_LANES and no active worker")

    addr = os.environ.get("GMAIL_ADDRESS", "").strip() or "dry-run@example.com"
    if mode == "spawn":
        msg = build_spawn_email(
            task,
            addr,
            persistent=persistent,
            worker_id=worker_id,
            worker_prompt=worker_prompt,
        )
    else:
        msg = build_monitor_email(task, addr)

    return _deliver_email(board, msg, mode=mode, task_id=task["task_id"], room=task.get("room", ""))


def retry_wake_task(
    board: SwarmBoard,
    task_id: str,
    *,
    wake_mode: str | None = None,
) -> dict[str, Any]:
    task = board.get_task(task_id, include_events=False)
    mode = (wake_mode or task.get("wake_mode") or "monitor").strip().lower()
    persistent = False
    worker_id: str | None = None
    worker_prompt = ""
    if mode == "spawn":
        workers = board.list_workers(lane=task["lane"])
        if workers:
            w = workers[0]
            persistent = bool(w.get("persistent"))
            worker_id = w.get("worker_id")
            worker_prompt = str(w.get("prompt_summary") or "")
    w_status, w_detail = maybe_wake_task(
        board,
        task,
        force_wake=True,
        wake_mode=mode,
        persistent=persistent,
        worker_id=worker_id,
        worker_prompt=worker_prompt,
    )
    return board.record_wake_result(task["task_id"], w_status, w_detail)


def maybe_wake_room_message(
    board: SwarmBoard,
    message: dict[str, Any],
    *,
    target_lane: str,
    force_wake: bool = False,
) -> tuple[str, str]:
    load_dotenv()
    lane = target_lane.strip().lower()
    if not lane:
        return ("skipped", "no target_lane")

    enabled = os.environ.get("SWARM_WAKE_ENABLED", "0").strip().lower() in {"1", "true", "yes", "on"}
    if not force_wake and not enabled:
        return ("skipped", "SWARM_WAKE_ENABLED is off")

    addr = os.environ.get("GMAIL_ADDRESS", "").strip() or "dry-run@example.com"
    prefix = lane_prefix(lane)
    room = message["room"]

    msg = EmailMessage()
    msg["From"] = addr
    msg["To"] = addr
    msg["Subject"] = f"{prefix} MSG room={room} #{message['id']}"
    b_bridge = board_bridge_name()
    b_dir = board_dir_str()
    msg.set_content(
        f"room: {room}\n"
        f"message_id: {message['id']}\n"
        f"from: {message['sender']}\n"
        f"target_lane: {lane}\n\n"
        f"body:\n{message['body']}\n\n"
        f"请通过 @{b_bridge} 在 {b_dir} 查看完整上下文："
        f"./swarmctl messages --room {room} --json，并视需要用 ./swarmctl post 回复或更新相关任务卡。\n"
    )
    return _deliver_email(board, msg, mode="message_ping", room=room)


def build_shutdown_email(worker: dict[str, Any], addr: str, *, reason: str = "") -> EmailMessage:
    wid = worker["worker_id"]
    lane = worker["lane"]
    prefix = worker.get("prefix") or lane_prefix(lane)
    b_bridge = board_bridge_name()
    b_dir = board_dir_str()

    msg = EmailMessage()
    msg["From"] = addr
    msg["To"] = addr
    msg["Subject"] = f"{prefix} SHUTDOWN {wid}"
    lines = [
        f"worker_id: {wid}",
        f"lane: {lane}",
        f"action: shutdown",
        f"reason: {reason.strip() or 'graceful retirement requested by lead'}",
        "",
        "shutdown_instructions:",
        f"1. 本条消息由主控 Agent 发出，用于优雅下线你在 lane={lane} 上的常驻任务（swarm-{lane}）。",
        f"2. 请立刻调用定时任务工具（schedules:list 找到本会话创建的 swarm-{lane} Gmail Monitor，再调用 schedules:mark_completed 或 schedules:delete 停用它），停止后续触发。",
        f"3. 停用后，通过 @{b_bridge} 在 {b_dir} 回写最终状态：./swarmctl worker-status --worker-id {wid} --status stopped",
        "4. 完成后无需再认领任何新任务，直接简短回复确认已下线即可。",
    ]
    msg.set_content("\n".join(lines) + "\n")
    return msg


def retire_worker(
    board: SwarmBoard,
    worker_id: str,
    *,
    reason: str = "",
    force_stop: bool = False,
) -> dict[str, Any]:
    load_dotenv()
    worker = board.get_worker(worker_id)
    if force_stop or not worker["persistent"] or worker["status"] == "stopped":
        updated = board.update_worker_status(worker["worker_id"], "stopped")
        return {
            "worker": updated,
            "wake_status": "skipped",
            "wake_detail": "force stopped or non-persistent worker",
        }

    retiring = board.update_worker_status(worker["worker_id"], "retiring")
    addr = os.environ.get("GMAIL_ADDRESS", "").strip() or "dry-run@example.com"
    msg = build_shutdown_email(retiring, addr, reason=reason)
    w_status, w_detail = _deliver_email(board, msg, mode="shutdown", room=retiring.get("room", ""))
    return {
        "worker": retiring,
        "wake_status": w_status,
        "wake_detail": w_detail,
    }


def rotate_worker(
    board: SwarmBoard,
    worker_id: str,
    *,
    title: str = "",
    goal: str = "",
    worker_prompt: str = "",
    handoff: str = "",
    reason: str = "context rotation",
    created_by: str = "agy",
) -> dict[str, Any]:
    old = board.get_worker(worker_id)
    retire_res = retire_worker(board, old["worker_id"], reason=reason, force_stop=False)

    lane = old["lane"]
    prefix = old.get("prefix") or lane_prefix(lane)
    room = old.get("room") or lane
    project = old.get("project") or ""
    tb = old.get("target_bridge") or ""
    prompt = worker_prompt.strip() or old.get("prompt_summary") or ""
    handoff_title = title.strip() or f"Take over lane {lane} from {old['worker_id']}"
    base_goal = (
        goal.strip()
        or f"接替上一任常驻 worker ({old['worker_id']}) 负责 lane={lane}。"
        f"先读取 room={room} 的历史消息（./swarmctl messages --room {room} --json）、项目 HANDOFF.md / project.yaml 与相关 Skill，确认上下文后回写 done 就绪。"
    )
    handoff_goal = (
        f"【上一任 Lead/Worker 交接包（开工必读）】\n{handoff.strip()}\n\n{base_goal}"
        if handoff.strip()
        else base_goal
    )

    new_worker = board.register_worker(
        lane=lane,
        prefix=prefix,
        project=project,
        room=room,
        kind=old.get("kind") or "cloud",
        persistent=True,
        prompt_summary=prompt or handoff_goal,
        target_bridge=tb,
    )
    handoff_task = board.create_task(
        lane=lane,
        title=handoff_title,
        goal=handoff_goal,
        created_by=created_by,
        project=project,
        room=room,
        wake_mode="spawn",
        target_bridge=tb,
    )
    w_status, w_detail = maybe_wake_task(
        board,
        handoff_task,
        force_wake=True,
        wake_mode="spawn",
        persistent=True,
        worker_id=new_worker["worker_id"],
        worker_prompt=prompt,
    )
    handoff_task = board.record_wake_result(handoff_task["task_id"], w_status, w_detail)
    return {
        "retired": retire_res,
        "new_worker": new_worker,
        "handoff_task": handoff_task,
        "should_wait": handoff_task["wake_status"] == "sent",
    }


import re

_LEAD_TAG_RE = re.compile(r"(SWARM-(?:LEAD-[A-Za-z0-9_-]+|[A-Za-z0-9_-]+-LEAD))")
_S2E_MODE_RE = re.compile(r"(swarm\s+it\s+to\s+the\s+end|swarm2end|\bs2e\b)", re.IGNORECASE)
_BARRIER_DONE_STATUSES = {"done", "blocked", "failed", "cancelled"}
S2E_REVIEW_LANE = "s2e-review"


def is_s2e_mode(task: dict[str, Any]) -> bool:
    """Return True when a task explicitly enables Swarm2End / s2e goal mode."""
    if task.get("s2e_mode"):
        return True
    for field in ("title", "goal", "payload"):
        if _S2E_MODE_RE.search(str(task.get(field) or "")):
            return True
    return False


def _max_s2e_rounds() -> int:
    try:
        return max(1, int(os.environ.get("SWARM_S2E_MAX_ROUNDS", "5")))
    except ValueError:
        return 5


def build_s2e_reviewer_email(
    parent_task: dict[str, Any],
    children: list[dict[str, Any]],
    review_task: dict[str, Any],
    sender_addr: str,
    round_num: int,
) -> EmailMessage:
    gemini_addr = os.environ.get("SWARM_GEMINI_EMAIL", DEFAULT_GEMINI_EMAIL).strip() or DEFAULT_GEMINI_EMAIL
    pid = parent_task["task_id"]
    rid = review_task["task_id"]
    room = parent_task.get("room") or "default"
    b_dir = board_dir_str()
    b_bridge = board_bridge_name()
    msg = EmailMessage()
    msg["From"] = sender_addr
    msg["To"] = gemini_addr
    msg["Subject"] = f"Swarm S2E Reviewer R{round_num} [{rid}] {pid}"

    lines = [
        f"你现在是 **Swarm2End (s2e) 一次性独立评审 Agent**（第 {round_num} 轮，task_id={rid}，parent={pid}，room={room}）。",
        "【隔离与销毁规则】",
        "- 你是一次性评审者（persistent=false），提交判决后立即销毁。",
        "- 严禁与主 Agent 直接聊天、严禁修改业务代码、严禁派生任何子 Agent。",
        "- 请只基于最终目标、所有子任务产物与实测证据做客观验收。",
        "",
        f"最终目标（{pid}）：{parent_task.get('title', '')}",
        str(parent_task.get("goal") or ""),
        "",
        "本轮子任务结果：",
    ]
    for child in children:
        lines.append(
            f"- {child['task_id']} [{child['lane']}] status={child['status']} "
            f"output_ref={child.get('output_ref') or '-'}"
        )
        summary = str(child.get("result_summary") or "").strip()
        if summary:
            lines.append(f"  summary: {summary}")
    lines.extend([
        "",
        f"执行工具：请务必通过 @{b_bridge} 在 nas 的看板目录 {b_dir} 操作（如需核验 mac/pc 等其他设备上的产物，也统一通过 @{b_bridge} 只读检查）。",
        f"只读查看房间进展：./swarmctl --json messages --room {room} --limit 30",
        "",
        f"评审完成后，**必须**通过 @{b_bridge} 在 nas 的 {b_dir} 执行以下命令二选一回写（不要自行发邮件给主 Agent）：",
        f"- 达标（PASS）：./swarmctl finish --task-id {rid} --owner gemini-s2e-reviewer --status done --output-ref 'PASS' --summary '<用简洁大白话 in plain 直接向用户汇报最终成果>'",
        f"- 未达标（REJECT）：./swarmctl finish --task-id {rid} --owner gemini-s2e-reviewer --status done --output-ref 'REJECT' --summary '<列出具体缺口、未达标项和返工要求>'",
    ])
    msg.set_content("\n".join(lines) + "\n")
    return msg


def _handle_s2e_review_verdict(
    board: SwarmBoard,
    review_task: dict[str, Any],
    parent: dict[str, Any],
    *,
    force_wake: bool = False,
) -> tuple[str, str]:
    pid = parent["task_id"]
    rid = review_task["task_id"]
    if review_task.get("archived"):
        return ("skipped", f"s2e reviewer {rid} already archived")

    r_status = str(review_task.get("status") or "").lower()
    verdict_raw = str(review_task.get("output_ref") or "").strip().upper()
    summary = str(review_task.get("result_summary") or "").strip()

    # Destroy one-shot reviewer task immediately after handling
    try:
        board.archive_tasks(task_id=rid)
    except Exception:
        pass

    if r_status != "done" or not (verdict_raw.startswith("PASS") or verdict_raw.startswith("REJECT")):
        board.record_parent_callback_event(
            pid,
            status="s2e_review_error",
            detail=f"{rid}:status={r_status}:verdict={verdict_raw[:40]}",
            actor="s2e-gate",
        )
        return ("skipped", f"s2e reviewer {rid} ended abnormally (status={r_status}, verdict={verdict_raw[:40]!r})")

    is_pass = verdict_raw.startswith("PASS")
    enabled = os.environ.get("SWARM_WAKE_ENABLED", "0").strip().lower() in {"1", "true", "yes", "on"}
    tag = extract_lead_callback_tag(parent, board=board) or "SWARM-LEAD-S2E"
    addr = os.environ.get("GMAIL_ADDRESS", "").strip() or "dry-run@example.com"
    room = parent.get("room") or "default"
    b_bridge = board_bridge_name()
    b_dir = board_dir_str()

    if is_pass:
        board.update_task(
            task_id=pid,
            status="done",
            result_summary=summary or "S2E reviewer passed.",
            note=f"s2e_review PASS by {rid}",
        )
        if not force_wake and not enabled:
            board.record_parent_callback_event(pid, status="skipped", detail=f"s2e_pass:{rid}", actor="s2e-gate")
            return ("skipped", "S2E PASS (SWARM_WAKE_ENABLED is off)")
        msg = EmailMessage()
        msg["From"] = addr
        msg["To"] = addr
        msg["Subject"] = f"[{tag}] S2E PASS {pid}"
        msg.set_content(
            f"Swarm2End (s2e) 评审通过，任务 {pid} 已收尾（结果 in plain）：\n\n{summary}\n\n"
            f"如需进一步核查，请通过 @{b_bridge} 在 nas（{b_dir}）查看 room={room}。\n"
        )
        status, detail = _deliver_email(board, msg, mode="s2e_pass", task_id=pid, room=room)
        board.record_parent_callback_event(pid, status=status, detail=f"s2e_pass:{rid}", actor="s2e-gate")
        return (status, f"S2E PASS ({detail})")

    # REJECT -> check round limit, then wake Lead to keep working
    review_rounds = sum(
        1 for ev in (parent.get("events") or []) if ev.get("event_type") == "callback_s2e_review"
    )
    max_rounds = _max_s2e_rounds()
    if review_rounds >= max_rounds:
        board.update_task(
            task_id=pid,
            status="blocked",
            result_summary=f"S2E max rounds ({max_rounds}) reached. Last REJECT: {summary}",
            note=f"s2e max rounds reached at {rid}",
        )
        return ("blocked", f"S2E max rounds ({max_rounds}) reached")

    if not force_wake and not enabled:
        board.record_parent_callback_event(pid, status="skipped", detail=f"s2e_reject:{rid}:r{review_rounds}", actor="s2e-gate")
        return ("skipped", f"S2E REJECT R{review_rounds} (SWARM_WAKE_ENABLED is off)")

    msg = EmailMessage()
    msg["From"] = addr
    msg["To"] = addr
    msg["Subject"] = f"[{tag}] S2E REJECT R{review_rounds} {pid} - 继续干活"
    msg.set_content(
        f"Swarm2End (s2e) 第 {review_rounds}/{max_rounds} 轮评审未通过（reviewer={rid} 已销毁）。\n"
        f"请通过 @{b_bridge} 在 nas（{b_dir}）继续推进任务 {pid}（room={room}）并针对以下缺口返工：\n\n{summary}\n\n"
        f"【强制铁律】收到 REJECT 严禁停下来问用户拍板，必须立刻派发返工子卡或执行返工并 finish；"
        f"返工完成后系统会自动再次派生新的一次性评审 Agent，若停滞不前服务端将自动催办并强制轮换新 Lead。"
    )
    status, detail = _deliver_email(board, msg, mode="s2e_reject", task_id=pid, room=room)
    board.record_parent_callback_event(pid, status=status, detail=f"s2e_reject:{rid}:r{review_rounds}", actor="s2e-gate")
    return (status, f"S2E REJECT R{review_rounds} ({detail})")


def build_lead_handoff_email(
    worker: dict[str, Any],
    addr: str,
    *,
    reason: str = "Lead 24h TTL reached",
    parent_task: dict[str, Any] | None = None,
) -> EmailMessage:
    prefix = worker.get("prefix") or lane_prefix(worker["lane"])
    wid = worker["worker_id"]
    lane = worker["lane"]
    room = worker.get("room") or lane
    b_dir = board_dir_str()
    b_bridge = board_bridge_name()
    pid = parent_task["task_id"] if parent_task else ""

    msg = EmailMessage()
    msg["From"] = addr
    msg["To"] = addr
    msg["Subject"] = f"{prefix} [ROTATE-HANDOFF] {wid} - 强制沉淀交接并轮换新 Lead"
    extra = f"（关联 S2E 父任务：{pid}）" if pid else ""
    msg.set_content(
        f"Lead 会话 {wid}（lane={lane}, room={room}）已触发轮换条件：{reason}{extra}。\n"
        f"请立即通过 @{b_bridge} 在 nas（{b_dir}）完成以下强制交接步骤：\n"
        f"1. 把用户提出的所有核心需求、验收红线、踩坑规范、必调工具与 Skill（如 Magpie/官方 Skill 等）落盘到项目 HANDOFF.md / project.yaml（通用规则同步更新到对应 Skill）。\n"
        f"2. 在房间留一份简明交接摘要：./swarmctl post --room {room} --sender {wid} --body '[HANDOFF] ...'\n"
        f"3. 执行轮换生成新 Lead 并退休当前会话：./swarmctl rotate-worker --worker-id {wid} --reason '{reason}' --handoff '<核心交接摘要、必读文件路径与 Skill 列表>'\n"
    )
    return msg


def request_lead_handoff(
    board: SwarmBoard,
    worker: dict[str, Any],
    *,
    reason: str = "Lead 24h TTL reached",
    parent_task: dict[str, Any] | None = None,
) -> tuple[str, str]:
    load_dotenv()
    addr = os.environ.get("GMAIL_ADDRESS", "").strip() or "dry-run@example.com"
    msg = build_lead_handoff_email(worker, addr, reason=reason, parent_task=parent_task)
    pid = parent_task["task_id"] if parent_task else ""
    return _deliver_email(board, msg, mode="lead_handoff", task_id=pid, room=worker.get("room") or worker["lane"])


def send_s2e_stall_nudge(
    board: SwarmBoard,
    parent_task: dict[str, Any],
    *,
    silent_min: int,
    strike: int = 1,
) -> tuple[str, str]:
    load_dotenv()
    pid = parent_task["task_id"]
    room = parent_task.get("room") or "default"
    tag = extract_lead_callback_tag(parent_task, board=board) or "SWARM-LEAD-S2E"
    addr = os.environ.get("GMAIL_ADDRESS", "").strip() or "dry-run@example.com"
    b_bridge = board_bridge_name()
    b_dir = board_dir_str()
    msg = EmailMessage()
    msg["From"] = addr
    msg["To"] = addr
    msg["Subject"] = f"[{tag}] S2E 停滞催办 #{strike} {pid} - 禁止躺平请立刻派卡返工"
    msg.set_content(
        f"S2E 父任务 {pid}（{parent_task.get('title', '')}，room={room}）尚未 PASS，"
        f"但已连续 {silent_min} 分钟处于「0 活跃子卡 + 0 活跃评审」的停滞状态（第 {strike} 次催办）。\n"
        f"请立即通过 @{b_bridge} 在 nas（{b_dir}）检查最新评审缺口并派发返工子卡，严禁停下来甩给用户拍板；"
        f"若继续停滞，服务端将强制触发 [ROTATE-HANDOFF] 轮换全新 Lead 会话。\n"
    )
    return _deliver_email(board, msg, mode="s2e_stall_nudge", task_id=pid, room=room)


def send_monitor_lead_alert(
    board: SwarmBoard,
    room: str,
    stalled_tasks: list[dict[str, Any]],
    *,
    silent_min: int,
    counts_str: str,
) -> tuple[str, str]:
    """Actively wake the room's Lead by email when todo/claimed/review tasks stall silently."""
    load_dotenv()
    if not stalled_tasks:
        return ("skipped", "no stalled tasks")
    tag = None
    for t in stalled_tasks:
        tag = extract_lead_callback_tag(t, board=board)
        if tag:
            break
    if not tag:
        # Fallback: look up any active Lead worker in this room
        try:
            for w in board.list_workers(room=room):
                if str(w.get("status") or "").lower() == "stopped":
                    continue
                prefix = str(w.get("prefix") or "").strip().strip("[]").strip()
                if prefix and ("LEAD" in prefix.upper() or "lead" in str(w.get("lane") or "").lower()):
                    tag = prefix
                    break
        except Exception:
            pass
    if not tag:
        return ("skipped", f"no lead callback tag for room={room}")
    addr = os.environ.get("GMAIL_ADDRESS", "").strip() or "dry-run@example.com"
    b_bridge = board_bridge_name()
    b_dir = board_dir_str()
    task_ids = ", ".join(str(t.get("task_id") or "") for t in stalled_tasks[:6])
    if len(stalled_tasks) > 6:
        task_ids += f" (+{len(stalled_tasks) - 6})"
    primary_tid = str(stalled_tasks[0].get("task_id") or "")
    msg = EmailMessage()
    msg["From"] = addr
    msg["To"] = addr
    msg["Subject"] = f"[{tag}] [monitor] 房间 {room} 静默 {silent_min} 分钟 - 请核查卡住任务"
    msg.set_content(
        f"房间 {room} 已连续静默 {silent_min} 分钟，仍有 {len(stalled_tasks)} 个活跃任务未完成"
        f"（{counts_str}）：{task_ids}。\n"
        f"可能是子任务回写邮件失效、执行异常中断或租约过期未被重新认领。\n"
        f"请立即通过 @{b_bridge} 在 nas（{b_dir}）检查看板状态并推进、重派或取消过期任务。\n"
    )
    return _deliver_email(board, msg, mode="monitor_lead_alert", task_id=primary_tid, room=room)


def extract_lead_callback_tag(
    parent_task: dict[str, Any],
    board: SwarmBoard | None = None,
) -> str | None:
    """Extract a ``SWARM-LEAD-*`` or ``SWARM-*-LEAD`` monitor tag from parent task metadata or its registered worker."""
    for field in ("payload", "goal", "title"):
        raw = str(parent_task.get(field) or "")
        match = _LEAD_TAG_RE.search(raw)
        if match:
            tag = match.group(1)
            if not tag.endswith("-"):
                return tag
    if board is not None:
        lane = str(parent_task.get("lane") or "").strip()
        if lane:
            try:
                workers = board.list_workers(lane=lane)
            except Exception:
                workers = []
            # Prefer active workers first
            workers_sorted = sorted(
                workers,
                key=lambda w: 0 if str(w.get("status") or "").lower() == "active" else 1,
            )
            for w in workers_sorted:
                prefix = str(w.get("prefix") or "").strip().strip("[]").strip()
                if prefix:
                    return prefix
        room = str(parent_task.get("room") or "").strip()
        if room:
            try:
                room_workers = board.list_workers(room=room)
            except Exception:
                room_workers = []
            room_workers_sorted = sorted(
                room_workers,
                key=lambda w: 0 if str(w.get("status") or "").lower() == "active" else 1,
            )
            for w in room_workers_sorted:
                if str(w.get("status") or "").lower() == "stopped":
                    continue
                prefix = str(w.get("prefix") or "").strip().strip("[]").strip()
                if prefix and _LEAD_TAG_RE.search(prefix):
                    return prefix
    return None


def build_parent_callback_email(
    parent_task: dict[str, Any],
    children: list[dict[str, Any]],
    sender_addr: str,
    tag: str,
) -> EmailMessage:
    pid = parent_task["task_id"]
    room = parent_task.get("room") or "default"
    total = len(children)
    msg = EmailMessage()
    msg["From"] = sender_addr
    msg["To"] = sender_addr
    msg["Subject"] = f"[{tag}] {pid} barrier {total}/{total} finished"

    lines = [
        f"主控任务 {pid}（room={room}）的 {total}/{total} 个子任务已全部进入终态，请汇总验收：",
        f"父任务：{parent_task.get('title', '')}",
        "",
    ]
    for child in children:
        lines.append(
            f"- {child['task_id']} [{child['lane']}] status={child['status']} "
            f"output_ref={child.get('output_ref') or '-'}"
        )
        summary = str(child.get("result_summary") or "").strip()
        if summary:
            lines.append(f"  summary: {summary}")
    lines.extend([
        "",
        f"执行工具：请通过 @{board_bridge_name()} 在 nas 的看板目录 {board_dir_str()} 核查。",
        f"核查命令：./swarmctl --json get --task-id {pid} && ./swarmctl --json messages --room {room} --limit 15",
    ])
    msg.set_content("\n".join(lines) + "\n")
    return msg


def maybe_callback_parent_on_finish(
    board: SwarmBoard,
    finished_task: dict[str, Any],
    *,
    force_wake: bool = False,
) -> tuple[str, str]:
    """Server-side barrier/join callback email when all children of parent_task_id finish."""
    load_dotenv()
    parent_id = str(finished_task.get("parent_task_id") or "").strip()
    if not parent_id:
        return ("skipped", "no parent_task_id")
    if str(finished_task.get("status") or "").lower() not in _BARRIER_DONE_STATUSES:
        return ("skipped", f"status '{finished_task.get('status')}' is not terminal")

    try:
        parent = board.get_task(parent_id, include_events=True)
    except KeyError:
        return ("skipped", f"parent task {parent_id} not found")

    # Case 1: One-shot S2E reviewer finished -> apply PASS/REJECT verdict and destroy reviewer
    if str(finished_task.get("lane") or "").lower() == S2E_REVIEW_LANE:
        if str(finished_task.get("status") or "").lower() in _BARRIER_DONE_STATUSES:
            return _handle_s2e_review_verdict(board, finished_task, parent, force_wake=force_wake)
        return ("skipped", "s2e reviewer not terminal")

    # Case 2: Normal child tasks -> exclude isolated s2e-review tasks from barrier count
    all_children = board.list_child_tasks(parent_id)
    children = [c for c in all_children if str(c.get("lane") or "").lower() != S2E_REVIEW_LANE]
    if not children:
        return ("skipped", "no child tasks")

    pending = [c for c in children if str(c.get("status") or "").lower() not in _BARRIER_DONE_STATUSES]
    if pending:
        done_n = len(children) - len(pending)
        active_or_woken = [
            c
            for c in pending
            if str(c.get("status") or "").lower() in {"running", "claimed"}
            or (
                str(c.get("status") or "").lower() == "todo"
                and str(c.get("wake_status") or "").lower() in {"sent", "dry_run"}
            )
        ]
        if not active_or_woken:
            stage_sig = ",".join(sorted(f"{c['task_id']}:{c['status']}" for c in children))
            enabled = os.environ.get("SWARM_WAKE_ENABLED", "0").strip().lower() in {"1", "true", "yes", "on"}
            if force_wake or enabled:
                tag = extract_lead_callback_tag(parent, board=board)
                if tag and board.claim_callback_event(
                    parent_id, event_type="callback_stage", detail=stage_sig, actor="callback"
                ):
                    sender_addr = os.environ.get("GMAIL_ADDRESS", "").strip() or "dry-run@example.com"
                    room = parent.get("room") or "default"
                    msg = EmailMessage()
                    msg["From"] = sender_addr
                    msg["To"] = sender_addr
                    msg["Subject"] = f"[{tag}] {parent_id} stage done ({done_n}/{len(children)}) - advance next"
                    next_lines = [
                        f"- {c['task_id']} [{c['lane']}] {c.get('title', '')}"
                        for c in pending
                    ]
                    msg.set_content(
                        f"主控任务 {parent_id}（room={room}）当前阶段已全部完工（{done_n}/{len(children)}），"
                        f"仅剩未唤醒的后续阶段子任务：\n"
                        + "\n".join(next_lines)
                        + f"\n\n请验收刚才完成的 {finished_task['task_id']} [{finished_task['lane']}]，"
                        f"确认通过后唤醒下一阶段子任务：\n"
                        f"./swarmctl --json retry-wake --task-id {pending[0]['task_id']} --wake-mode spawn\n"
                    )
                    status, detail = _deliver_email(board, msg, mode="callback", task_id=parent_id, room=room)
                    return (status, f"{tag} stage ({detail})")
        return ("waiting", f"{done_n}/{len(children)} children finished; waiting for {len(pending)} more")

    reject_count = sum(
        1 for ev in (parent.get("events") or []) if str(ev.get("detail") or "").startswith("s2e_reject:")
    )
    base_sig = ",".join(sorted(f"{c['task_id']}:{c['status']}" for c in children))
    child_sig = f"r{reject_count}|{base_sig}" if reject_count else base_sig
    for ev in reversed(parent.get("events") or []):
        if ev.get("event_type") in {"callback_sent", "callback_dry_run", "callback_s2e_review"} and ev.get("detail") == child_sig:
            return ("skipped", "barrier callback already sent for current child set")

    enabled = os.environ.get("SWARM_WAKE_ENABLED", "0").strip().lower() in {"1", "true", "yes", "on"}
    if not force_wake and not enabled:
        return ("skipped", "SWARM_WAKE_ENABLED is off")

    # S2E goal mode: spawn an isolated one-shot Reviewer instead of waking Lead directly
    if is_s2e_mode(parent):
        if not board.claim_callback_event(
            parent_id, event_type="callback_s2e_review", detail=child_sig, actor="s2e-gate"
        ):
            return ("skipped", "s2e review already triggered for current child set")
        round_num = 1 + sum(
            1 for ev in (parent.get("events") or []) if ev.get("event_type") == "callback_s2e_review"
        )
        parent_room = parent.get("room") or "default"
        review_room = f"{parent_room}:{S2E_REVIEW_LANE}"
        board.register_worker(
            lane=S2E_REVIEW_LANE,
            prefix=f"[SWARM-S2E-REV-R{round_num}]",
            persistent=False,
            room=review_room,
            prompt_summary=f"S2E one-shot reviewer R{round_num} for {parent_id}",
            target_bridge=board_bridge_name(),
        )
        review_task = board.create_task(
            lane=S2E_REVIEW_LANE,
            title=f"S2E 整体评审 R{round_num}: {parent.get('title', '')[:40]}",
            goal=f"Independent one-shot S2E review for {parent_id}",
            created_by="s2e-gate",
            project=parent.get("project") or "",
            room=review_room,
            wake_mode="spawn",
            parent_task_id=parent_id,
            max_hops=max(2, int(parent.get("max_hops") or 3)),
            target_bridge=board_bridge_name(),
        )
        addr = os.environ.get("GMAIL_ADDRESS", "").strip() or "dry-run@example.com"
        msg = build_s2e_reviewer_email(parent, children, review_task, addr, round_num)
        status, detail = _deliver_email(
            board, msg, mode="s2e_review", task_id=review_task["task_id"], room=review_room
        )
        board.record_wake_result(review_task["task_id"], status, detail)
        return (status, f"s2e-review R{round_num} ({review_task['task_id']}, {detail})")

    tag = extract_lead_callback_tag(parent, board=board)
    if not tag:
        return ("skipped", f"no [SWARM-LEAD-*] tag found on parent task {parent_id}")

    if not board.claim_callback_event(
        parent_id, event_type="callback_sent", detail=child_sig, actor="callback"
    ):
        return ("skipped", "barrier callback already sent for current child set")

    addr = os.environ.get("GMAIL_ADDRESS", "").strip() or "dry-run@example.com"
    msg = build_parent_callback_email(parent, children, addr, tag)
    status, detail = _deliver_email(board, msg, mode="callback", task_id=parent_id, room=parent.get("room", ""))
    return (status, f"{tag} ({detail})")
