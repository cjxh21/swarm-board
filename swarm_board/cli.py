"""Command-line interface (swarmctl) for local scripts, humans, and Gemini Bridge."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from .db import SwarmBoard
from .http_server import serve_http
from .wake import (
    lane_prefix,
    max_wakes_per_hour,
    maybe_callback_parent_on_finish,
    maybe_wake_room_message,
    maybe_wake_task,
    normalize_bridge_name,
    retire_worker,
    retry_wake_task,
    rotate_worker,
)


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _record_worker_session_url(
    board: SwarmBoard,
    task: dict[str, Any],
    owner: str,
    session_url: str,
) -> None:
    url = (session_url or "").strip()
    if not url or "<" in url or ">" in url or not url.startswith(("http://", "https://")):
        return
    room = (task.get("room") or "").strip()
    lane = (task.get("lane") or "").strip().lower()
    owner_clean = (owner or "").strip()
    workers = board.list_workers(room=room) if room else board.list_workers()
    target = None
    if owner_clean:
        for w in workers:
            if w.get("worker_id") == owner_clean:
                target = w
                break
    if target is None and lane:
        for w in workers:
            if (w.get("lane") or "").strip().lower() == lane and (not room or w.get("room") == room):
                target = w
                break
    if target is not None:
        status = target.get("status") or "active"
        if status == "spawning":
            status = "active"
        board.update_worker_status(target["worker_id"], status, session_url=url)
        return
    w = board.register_worker(
        lane=lane or "worker",
        prefix=lane_prefix(lane or "worker"),
        project=task.get("project") or "",
        room=room,
        kind="cloud",
        persistent=False,
        session_url=url,
        worker_id=owner_clean or None,
    )
    board.update_worker_status(w["worker_id"], "active", session_url=url)


def _has_worker_session_url(board: SwarmBoard, task: dict[str, Any], owner: str) -> bool:
    room = (task.get("room") or "").strip()
    lane = (task.get("lane") or "").strip().lower()
    owner_clean = (owner or "").strip()
    workers = board.list_workers(room=room) if room else board.list_workers()
    for w in workers:
        if not (w.get("session_url") or "").strip():
            continue
        if (owner_clean and w.get("worker_id") == owner_clean) or (
            lane and (w.get("lane") or "").strip().lower() == lane and (not room or w.get("room") == room)
        ):
            return True
    return False


def _print_board_table(board: dict[str, Any]) -> None:
    counts = board.get("counts", {})
    counts_str = " ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "empty"
    print(f"Swarm Board ({counts_str}) | reclaimed={board.get('reclaimed_expired', 0)}")
    tasks = board.get("tasks", [])
    if not tasks:
        print("  (no tasks)")
        return
    print(f"{'TASK_ID':<12} {'LANE':<12} {'STATUS':<10} {'OWNER':<18} {'WAKE':<8} TITLE")
    for t in tasks:
        owner = (t.get("owner") or "-")[:17]
        print(
            f"{t['task_id']:<12} {t['lane']:<12} {t['status']:<10} "
            f"{owner:<18} {t['wake_status']:<8} {t['title'][:48]}"
        )


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", default=argparse.SUPPRESS, help="Path to SQLite board file")
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Output JSON")
    p = argparse.ArgumentParser(prog="swarmctl", description="Swarm Board CLI")
    p.add_argument("--db", default=None, help="Path to SQLite board file")
    p.add_argument("--json", action="store_true", help="Output JSON")
    sub = p.add_subparsers(dest="cmd", required=True)

    c = sub.add_parser("create", parents=[common], help="Create a task card on the board")
    c.add_argument("--lane", required=True, help="Target lane (research, workspace, ops, local, ...)")
    c.add_argument("--title", required=True)
    c.add_argument("--goal", required=True)
    c.add_argument("--payload", default="")
    c.add_argument("--input-ref", default="")
    c.add_argument("--project", default="")
    c.add_argument("--room", default="")
    c.add_argument("--target-bridge", default="", help="Execution device bridge alias (devices.json / SWARM_BRIDGE_ALIASES) or full name")
    c.add_argument("--priority", type=int, default=0)
    c.add_argument("--created-by", default="agy")
    c.add_argument("--max-attempts", type=int, default=3)
    c.add_argument("--hop", type=int, default=0)
    c.add_argument("--max-hops", type=int, default=3)
    c.add_argument("--parent-task-id", default=None)
    c.add_argument("--task-id", default=None)
    c.add_argument("--s2e", action="store_true", help="Enable Swarm2End (s2e) one-shot reviewer gate on this task")
    c.add_argument("--wake-mode", default="monitor", choices=["monitor", "spawn", "none"])
    wake_grp = c.add_mutually_exclusive_group()
    wake_grp.add_argument("--wake", dest="wake", action="store_true", default=None)
    wake_grp.add_argument("--no-wake", dest="wake", action="store_false")

    sp = sub.add_parser("spawn", parents=[common], help="Dynamically spawn a new cloud Gemini Task via gemini@google.com")
    sp.add_argument("--lane", required=True)
    sp.add_argument("--title", required=True)
    sp.add_argument("--goal", required=True)
    sp.add_argument("--prompt", default="", help="Optional persona/instructions for the spawned cloud agent")
    sp.add_argument("--payload", default="")
    sp.add_argument("--input-ref", default="")
    sp.add_argument("--project", default="")
    sp.add_argument("--room", default="")
    sp.add_argument("--target-bridge", default="", help="Execution device bridge alias (devices.json / SWARM_BRIDGE_ALIASES) or full name")
    sp.add_argument("--created-by", default="agy")
    sp.add_argument("--persistent", action="store_true", help="Have the spawned Task register a Gmail Monitor for multi-turn")
    sp.add_argument("--s2e", action="store_true", help="Enable Swarm2End (s2e) one-shot reviewer gate on this task")
    sp.add_argument("--hop", type=int, default=0)
    sp.add_argument("--max-hops", type=int, default=3)

    cl = sub.add_parser("claim", parents=[common], help="Atomically claim next todo task in a lane")
    cl.add_argument("--lane", default=None)
    cl.add_argument("--owner", required=True)
    cl.add_argument("--lease", type=int, default=600)
    cl.add_argument("--task-id", default=None)
    cl.add_argument("--session-url", default=None, help="Optional direct Gemini session URL (https://gemini.google.com/app/<hex>)")

    hb = sub.add_parser("heartbeat", parents=[common], help="Extend lease for a claimed task")
    hb.add_argument("--task-id", required=True)
    hb.add_argument("--owner", required=True)
    hb.add_argument("--lease", type=int, default=600)
    hb.add_argument("--note", default="")

    fn = sub.add_parser("finish", parents=[common], help="Complete, review, block, or fail a task")
    fn.add_argument("--task-id", required=True)
    fn.add_argument("--owner", default=None)
    fn.add_argument("--status", default="done", choices=["done", "review", "blocked", "failed", "cancelled", "todo"])
    fn.add_argument("--summary", default="")
    fn.add_argument("--output-ref", default=None)
    fn.add_argument("--note", default="")
    fn.add_argument("--session-url", default=None, help="Optional direct Gemini session URL (https://gemini.google.com/app/<hex>)")

    gt = sub.add_parser("get", parents=[common], help="Get full task details and event history")
    gt.add_argument("--task-id", required=True)
    gt.add_argument("--no-events", action="store_true")

    wt = sub.add_parser("wait", parents=[common], help="Wait until a task reaches done/review/blocked/failed or timeout")
    wt.add_argument("--task-id", required=True)
    wt.add_argument("--timeout", type=float, default=120.0)
    wt.add_argument("--interval", type=float, default=2.0)

    bd = sub.add_parser("board", parents=[common], help="List tasks on the board")
    bd.add_argument("--lane", default=None)
    bd.add_argument("--status", default=None)
    bd.add_argument("--project", default=None)
    bd.add_argument("--include-archived", action="store_true", help="Include archived terminal tasks")
    bd.add_argument("--limit", type=int, default=50)

    cn = sub.add_parser("cancel", parents=[common], help="Cancel a task and release any active lease")
    cn.add_argument("--task-id", required=True)
    cn.add_argument("--actor", default="agy")
    cn.add_argument("--reason", default="")

    ar = sub.add_parser("archive", parents=[common], help="Archive completed/failed/cancelled tasks off the active board")
    ar.add_argument("--task-id", default=None)
    ar.add_argument("--lane", default=None)
    ar.add_argument("--project", default=None)
    ar.add_argument("--older-than-hours", type=float, default=None)

    ws = sub.add_parser("worker-status", parents=[common], help="Update a registered worker's status")
    ws.add_argument("--worker-id", required=True)
    ws.add_argument("--status", required=True, choices=["spawning", "active", "retiring", "stopped"])
    ws.add_argument("--session-url", default=None, help="Optional direct Gemini session URL (https://gemini.google.com/app/...)")

    rl = sub.add_parser("register-lead", parents=[common], help="Register or update a Lead session URL for a room (works for user-started chats)")
    rl.add_argument("--room", required=True)
    rl.add_argument("--session-url", required=True, help="Direct Gemini session URL (https://gemini.google.com/app/...)")
    rl.add_argument("--lane", default="", help="Lead lane name (defaults to <room>-lead)")
    rl.add_argument("--prefix", default="", help="Optional callback email subject prefix (e.g. [SWARM-LEAD-TAG])")
    rl.add_argument("--project", default="")
    rl.add_argument("--summary", default="User-initiated Lead session")

    rwk = sub.add_parser("retire-worker", parents=[common], help="Gracefully retire a persistent worker and disable its cloud Monitor")
    rwk.add_argument("--worker-id", required=True)
    rwk.add_argument("--reason", default="")
    rwk.add_argument("--force", action="store_true", help="Mark stopped locally without sending shutdown email")

    rot = sub.add_parser("rotate-worker", parents=[common], help="Retire an aging persistent worker and spawn a fresh replacement on the same lane/room")
    rot.add_argument("--worker-id", required=True)
    rot.add_argument("--title", default="")
    rot.add_argument("--goal", default="")
    rot.add_argument("--prompt", default="")
    rot.add_argument("--handoff", default="", help="Distilled handoff summary (user requirements, norms, skills, blockers)")
    rot.add_argument("--reason", default="context rotation")
    rot.add_argument("--created-by", default="agy")

    wl = sub.add_parser("workers", parents=[common], help="List registered workers")
    wl.add_argument("--lane", default=None)
    wl.add_argument("--status", default=None)

    pm = sub.add_parser("post", parents=[common], help="Post a message to a shared project/task room")
    pm.add_argument("--room", required=True)
    pm.add_argument("--sender", required=True)
    pm.add_argument("--body", required=True)
    pm.add_argument("--target-lane", default="")
    pm.add_argument("--wake", action="store_true", help="Send Gmail Monitor ping to target-lane")

    rm = sub.add_parser("messages", parents=[common], help="Read messages in a shared room")
    rm.add_argument("--room", required=True)
    rm.add_argument("--after-id", type=int, default=0)
    rm.add_argument("--limit", type=int, default=50)

    rw = sub.add_parser("retry-wake", parents=[common], help="Re-send the wakeup or spawn email for an existing task")
    rw.add_argument("--task-id", required=True)
    rw.add_argument("--wake-mode", default=None, choices=["monitor", "spawn"])

    sh = sub.add_parser("serve-http", parents=[common], help="Run Streamable HTTP MCP server for multi-device sharing")
    sh.add_argument("--host", default=None, help="Bind host (default SWARM_HTTP_HOST or 127.0.0.1)")
    sh.add_argument("--port", type=int, default=None, help="Bind port (default SWARM_HTTP_PORT or 17630)")
    sh.add_argument("--token", default=None, help="Optional Bearer token (default SWARM_HTTP_TOKEN)")

    sub.add_parser("quota", parents=[common], help="Show local dispatch counts and latest account quota snapshot")

    sq = sub.add_parser("set-quota", parents=[common], help="Record a Gemini account 5h/weekly quota snapshot")
    sq.add_argument("--five-hour-pct", type=float, default=None)
    sq.add_argument("--five-hour-reset", default="")
    sq.add_argument("--weekly-pct", type=float, default=None)
    sq.add_argument("--weekly-reset", default="")
    sq.add_argument("--plan", default="")
    sq.add_argument("--source", default="cli")
    sq.add_argument("--note", default="")

    s2e_cmd = sub.add_parser("set-s2e", parents=[common], help="Toggle Swarm2End (s2e) mode on an existing task card")
    s2e_cmd.add_argument("--task-id", required=True)
    s2e_grp = s2e_cmd.add_mutually_exclusive_group(required=True)
    s2e_grp.add_argument("--on", dest="enabled", action="store_true")
    s2e_grp.add_argument("--off", dest="enabled", action="store_false")
    s2e_cmd.add_argument("--actor", default="cli")

    iw = sub.add_parser("init", parents=[common], help="Interactive or non-interactive setup wizard for .env, devices.json, and mcp_config.example.json")
    iw.add_argument("--non-interactive", action="store_true", help="Do not prompt; use CLI flags and defaults")
    iw.add_argument("--output-dir", default=None, help="Target directory to write generated files (default: project root)")
    iw.add_argument("--board-bridge", default=None, help="Default Gemini Bridge name hosting this board")
    iw.add_argument("--gmail", default=None, help="Gmail address for wakeups/spawns")
    iw.add_argument("--app-password", default=None, help="Google 16-char App Password")
    iw.add_argument("--aliases", default=None, help="Device aliases: JSON or comma-separated alias=Bridge Name pairs")
    iw.add_argument("--mode", choices=["stdio", "http"], default=None, help="MCP transport mode for mcp_config.example.json")
    iw.add_argument("--http-host", default=None, help="HTTP MCP bind host (default: 0.0.0.0)")
    iw.add_argument("--http-port", type=int, default=None, help="HTTP MCP bind port (default: 17630)")
    iw.add_argument("--http-token", default=None, help="Optional Bearer token for HTTP MCP")
    iw.add_argument("--server-url", default=None, help="Client-facing HTTP MCP URL (e.g. http://<tailscale-ip>:17630/mcp)")
    iw.add_argument("--wake-enabled", choices=["0", "1"], default=None, help="Enable automatic Gmail wakeups (0 or 1)")
    iw.add_argument("--proxy", default=None, help="Optional HTTP CONNECT proxy URL or 'direct'")
    iw.add_argument("--force", action="store_true", help="Overwrite existing generated files")

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "init":
        from pathlib import Path

        root = Path(__file__).resolve().parent.parent
        if str(root) not in sys.path:
            sys.path.insert(0, str(root))
        from scripts.init_wizard import run_init_wizard

        res = run_init_wizard(
            output_dir=Path(args.output_dir).expanduser().resolve() if args.output_dir else root,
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
            _print_json(res)
        else:
            print(f"Generated {len(res['files'])} file(s) in {res['output_dir']}:")
            for item in res["files"]:
                print(f"  - {item['path']} ({item['status']})")
        return 0

    board = SwarmBoard(args.db)

    try:
        if args.cmd == "set-s2e":
            task = board.set_s2e_mode(args.task_id, args.enabled, actor=args.actor)
            if args.json:
                _print_json(task)
            else:
                print(f"Updated {task['task_id']} s2e_mode={'on' if task['s2e_mode'] else 'off'}")
            return 0

        if args.cmd == "create":
            task = board.create_task(
                lane=args.lane,
                title=args.title,
                goal=args.goal,
                payload=args.payload,
                input_ref=args.input_ref,
                priority=args.priority,
                created_by=args.created_by,
                max_attempts=args.max_attempts,
                task_id=args.task_id,
                project=args.project,
                room=args.room,
                wake_mode=args.wake_mode,
                hop_count=args.hop,
                max_hops=args.max_hops,
                parent_task_id=args.parent_task_id,
                target_bridge=normalize_bridge_name(args.target_bridge),
                s2e_mode=bool(args.s2e),
            )
            w_status, w_detail = maybe_wake_task(board, task, force_wake=args.wake, wake_mode=args.wake_mode)
            task = board.record_wake_result(task["task_id"], w_status, w_detail)
            if args.json:
                _print_json(task)
            else:
                print(f"Created {task['task_id']} [{task['lane']}] wake={task['wake_status']} ({task['wake_detail']})")
            return 0

        if args.cmd == "spawn":
            prefix = lane_prefix(args.lane)
            tb = normalize_bridge_name(args.target_bridge)
            worker = board.register_worker(
                lane=args.lane,
                prefix=prefix,
                project=args.project,
                room=args.room,
                kind="cloud",
                persistent=args.persistent,
                prompt_summary=args.prompt or args.goal,
                target_bridge=tb,
            )
            task = board.create_task(
                lane=args.lane,
                title=args.title,
                goal=args.goal,
                payload=args.payload,
                input_ref=args.input_ref,
                created_by=args.created_by,
                project=args.project,
                room=worker["room"],
                wake_mode="spawn",
                hop_count=args.hop,
                max_hops=args.max_hops,
                target_bridge=tb,
                s2e_mode=bool(args.s2e),
            )
            w_status, w_detail = maybe_wake_task(
                board,
                task,
                force_wake=True,
                wake_mode="spawn",
                persistent=args.persistent,
                worker_id=worker["worker_id"],
                worker_prompt=args.prompt,
            )
            task = board.record_wake_result(task["task_id"], w_status, w_detail)
            res = {"worker": worker, "task": task}
            if args.json:
                _print_json(res)
            else:
                print(
                    f"Spawned {worker['worker_id']} ({'persistent' if args.persistent else 'one-shot'}) "
                    f"task={task['task_id']} wake={task['wake_status']} ({task['wake_detail']})"
                )
            return 0

        if args.cmd == "claim":
            task = board.claim_task(
                lane=args.lane,
                owner=args.owner,
                lease_seconds=args.lease,
                task_id=args.task_id,
            )
            if task is not None and args.session_url:
                _record_worker_session_url(board, task, args.owner, args.session_url)
            warn = None
            if task is not None and not _has_worker_session_url(board, task, args.owner):
                warn = "Missing session_url: extract <hex> from /working_dir/c_<hex> and run worker-status/finish with --session-url 'https://gemini.google.com/app/<hex>'"
            if args.json:
                out: dict[str, Any] = {"claimed": task is not None, "task": task}
                if warn:
                    out["session_url_warning"] = warn
                _print_json(out)
            elif task is None:
                print("No claimable task available.")
            else:
                print(f"Claimed {task['task_id']} [{task['lane']}] attempt={task['attempt']} lease_until={task['lease_until_iso']}")
                if warn:
                    print(f"[WARN] {warn}", file=sys.stderr)
            return 0

        if args.cmd == "heartbeat":
            task = board.heartbeat_task(
                task_id=args.task_id,
                owner=args.owner,
                lease_seconds=args.lease,
                note=args.note,
            )
            if args.json:
                _print_json(task)
            else:
                print(f"Heartbeat OK for {task['task_id']} lease_until={task['lease_until_iso']}")
            return 0

        if args.cmd == "finish":
            task = board.update_task(
                task_id=args.task_id,
                status=args.status,
                owner=args.owner,
                output_ref=args.output_ref,
                result_summary=args.summary,
                note=args.note,
            )
            if args.session_url:
                _record_worker_session_url(board, task, args.owner or task.get("owner") or "", args.session_url)
            warn = None
            if not _has_worker_session_url(board, task, args.owner or task.get("owner") or ""):
                warn = "Missing session_url: extract <hex> from /working_dir/c_<hex> and pass --session-url 'https://gemini.google.com/app/<hex>' so the board shows the chat link"
            cb_status, cb_detail = maybe_callback_parent_on_finish(board, task)
            task["callback"] = {"status": cb_status, "detail": cb_detail}
            if warn:
                task["session_url_warning"] = warn
            if args.json:
                _print_json(task)
            else:
                print(
                    f"Updated {task['task_id']} -> {task['status']} "
                    f"(output_ref={task['output_ref'] or '-'}, callback={cb_status}: {cb_detail})"
                )
                if warn:
                    print(f"[WARN] {warn}", file=sys.stderr)
            return 0

        if args.cmd == "get":
            task = board.get_task(args.task_id, include_events=not args.no_events)
            _print_json(task)
            return 0

        if args.cmd == "wait":
            res = board.wait_task(args.task_id, timeout_seconds=args.timeout, poll_interval=args.interval)
            if args.json:
                _print_json(res)
            else:
                t = res["task"]
                tag = "TIMEOUT" if res["timed_out"] else "DONE"
                print(f"[{tag}] {t['task_id']} status={t['status']} output_ref={t['output_ref'] or '-'}")
            return 0

        if args.cmd == "board":
            res = board.list_board(
                lane=args.lane,
                status=args.status,
                project=args.project,
                include_archived=args.include_archived,
                limit=args.limit,
            )
            if args.json:
                _print_json(res)
            else:
                _print_board_table(res)
            return 0

        if args.cmd == "cancel":
            task = board.cancel_task(args.task_id, actor=args.actor, reason=args.reason)
            if args.json:
                _print_json(task)
            else:
                print(f"Cancelled {task['task_id']} [{task['lane']}]")
            return 0

        if args.cmd == "archive":
            res = board.archive_tasks(
                task_id=args.task_id,
                lane=args.lane,
                project=args.project,
                older_than_hours=args.older_than_hours,
            )
            if args.json:
                _print_json(res)
            else:
                print(f"Archived {res['archived_count']} task(s)")
            return 0

        if args.cmd == "retry-wake":
            task = retry_wake_task(board, args.task_id, wake_mode=args.wake_mode)
            if args.json:
                _print_json(task)
            else:
                print(f"Retried wake for {task['task_id']} [{task['lane']}] wake={task['wake_status']} ({task['wake_detail']})")
            return 0

        if args.cmd == "serve-http":
            return serve_http(args.db, host=args.host, port=args.port, token=args.token)

        if args.cmd == "quota":
            res = board.get_quota_status(hourly_limit=max_wakes_per_hour())
            if args.json:
                _print_json(res)
            else:
                lu = res["local_usage"]
                snap = res["account_snapshot"]
                print(
                    f"Quota [{res['advisory']}] | 1h={lu['wakes_last_1h']}/{lu['hourly_limit']} "
                    f"5h={lu['wakes_last_5h']}(spawns={lu['spawns_last_5h']}) "
                    f"7d={lu['wakes_last_7d']} active_workers={lu['active_persistent_workers']}/{lu['max_active_schedules']}"
                )
                if snap:
                    print(
                        f"  Account snapshot ({snap['source']}, {snap['updated_at_iso']}): "
                        f"5h={snap['five_hour_pct']}% ({snap['five_hour_reset'] or '-'}), "
                        f"weekly={snap['weekly_pct']}% ({snap['weekly_reset'] or '-'})"
                    )
            return 0

        if args.cmd == "set-quota":
            board.set_quota_snapshot(
                five_hour_pct=args.five_hour_pct,
                five_hour_reset=args.five_hour_reset,
                weekly_pct=args.weekly_pct,
                weekly_reset=args.weekly_reset,
                plan=args.plan,
                source=args.source,
                note=args.note,
            )
            res = board.get_quota_status(hourly_limit=max_wakes_per_hour())
            if args.json:
                _print_json(res)
            else:
                print(f"Quota snapshot saved (advisory={res['advisory']})")
            return 0

        if args.cmd == "worker-status":
            w = board.update_worker_status(args.worker_id, args.status, session_url=args.session_url)
            if args.json:
                _print_json(w)
            else:
                print(f"Worker {w['worker_id']} -> {w['status']}")
            return 0

        if args.cmd == "register-lead":
            lane = (args.lane or f"{args.room}-lead").strip()
            existing = next(
                (
                    w
                    for w in board.list_workers(status="active")
                    if w.get("room") == args.room
                    and ("lead" in (w.get("lane") or "").lower() or "LEAD" in (w.get("prefix") or "").upper())
                ),
                None,
            )
            if existing:
                w = board.update_worker_status(existing["worker_id"], "active", session_url=args.session_url)
            else:
                prefix = (args.prefix or lane_prefix(lane)).strip()
                w = board.register_worker(
                    lane=lane,
                    prefix=prefix,
                    project=args.project,
                    room=args.room,
                    kind="cloud",
                    persistent=True,
                    prompt_summary=args.summary,
                    target_bridge="Swarm_Task_Hub",
                )
                w = board.update_worker_status(w["worker_id"], "active", session_url=args.session_url)
            if args.json:
                _print_json(w)
            else:
                print(f"Lead {w['worker_id']} [{w['room']}] -> {w.get('session_url', '')}")
            return 0

        if args.cmd == "retire-worker":
            res = retire_worker(board, args.worker_id, reason=args.reason, force_stop=args.force)
            if args.json:
                _print_json(res)
            else:
                w = res["worker"]
                print(f"Worker {w['worker_id']} -> {w['status']} (wake={res['wake_status']}: {res['wake_detail']})")
            return 0

        if args.cmd == "rotate-worker":
            res = rotate_worker(
                board,
                args.worker_id,
                title=args.title,
                goal=args.goal,
                worker_prompt=args.prompt,
                handoff=args.handoff,
                reason=args.reason,
                created_by=args.created_by,
            )
            if args.json:
                _print_json(res)
            else:
                nw = res["new_worker"]
                ht = res["handoff_task"]
                print(f"Rotated -> new worker {nw['worker_id']} handoff_task={ht['task_id']} wake={ht['wake_status']}")
            return 0

        if args.cmd == "workers":
            workers = board.list_workers(lane=args.lane, status=args.status)
            if args.json:
                _print_json({"workers": workers})
            else:
                for w in workers:
                    mode = "persistent" if w["persistent"] else "one-shot"
                    aging_tag = " [AGING]" if w.get("aging") else ""
                    print(
                        f"{w['worker_id']:<20} {w['lane']:<12} {w['status']:<10} "
                        f"{mode:<11} done={w.get('tasks_completed', 0):<3} {w['prefix']}{aging_tag}"
                    )
                if not workers:
                    print("(no workers)")
            return 0

        if args.cmd == "post":
            msg = board.post_message(
                room=args.room,
                sender=args.sender,
                body=args.body,
                target_lane=args.target_lane,
            )
            w_status, w_detail = ("skipped", "wake not requested")
            if args.wake and args.target_lane:
                w_status, w_detail = maybe_wake_room_message(board, msg, target_lane=args.target_lane, force_wake=True)
            out = {"message": msg, "wake_status": w_status, "wake_detail": w_detail}
            if args.json:
                _print_json(out)
            else:
                print(f"Posted #{msg['id']} in room={msg['room']} wake={w_status}")
            return 0

        if args.cmd == "messages":
            msgs = board.read_messages(room=args.room, after_id=args.after_id, limit=args.limit)
            if args.json:
                _print_json({"room": args.room, "messages": msgs})
            else:
                for m in msgs:
                    tgt = f" -> @{m['target_lane']}" if m["target_lane"] else ""
                    print(f"#{m['id']} [{m['created_at_iso']}] {m['sender']}{tgt}: {m['body']}")
                if not msgs:
                    print("(no messages)")
            return 0

    except Exception as exc:
        if args.json:
            _print_json({"error": f"{type(exc).__name__}: {exc}"})
        else:
            print(f"Error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
