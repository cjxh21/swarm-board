"""Zero-dependency MCP stdio server (JSON-RPC 2.0) for Antigravity (agy) / Codex."""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path
from typing import Any

from . import __version__
from .db import SwarmBoard
from .wake import (
    DEFAULT_BOARD_BRIDGE,
    lane_prefix,
    max_wakes_per_hour,
    maybe_wake_room_message,
    maybe_wake_task,
    normalize_bridge_name,
    retire_worker,
    retry_wake_task,
    rotate_worker,
)

PROTOCOL_VERSION = "2024-11-05"
_SUPPORTED_PROTOCOLS = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}
_CACHED_ICONS: list[dict[str, Any]] | None = None


def _server_icons() -> list[dict[str, Any]]:
    global _CACHED_ICONS
    if _CACHED_ICONS is not None:
        return _CACHED_ICONS
    icon_path = Path(__file__).resolve().parent / "static" / "icon.png"
    try:
        b64 = base64.b64encode(icon_path.read_bytes()).decode("ascii")
        _CACHED_ICONS = [
            {
                "src": f"data:image/png;base64,{b64}",
                "mimeType": "image/png",
                "sizes": ["256x256"],
            }
        ]
    except OSError:
        _CACHED_ICONS = []
    return _CACHED_ICONS

TOOLS: list[dict[str, Any]] = [
    {
        "name": "swarm_spawn_cloud_agent",
        "description": (
            "Dynamically spawn a brand-new cloud Gemini Task subagent by sending an email to gemini@google.com. "
            "Set persistent=false for a clean one-shot subagent, or persistent=true to have the new Task "
            "register its own Gmail Monitor ([SWARM-<LANE>]) for ongoing multi-turn communication via swarm-board."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "lane": {"type": "string", "description": "Subagent lane name, e.g. proj-alpha-reviewer or research-1"},
                "title": {"type": "string", "description": "Short task title"},
                "goal": {"type": "string", "description": "Goal for the newly spawned cloud Gemini Task"},
                "worker_prompt": {"type": "string", "description": "Optional custom persona/rules for this cloud subagent", "default": ""},
                "payload": {"type": "string", "default": ""},
                "input_ref": {"type": "string", "default": ""},
                "project": {"type": "string", "description": "Project name or path", "default": ""},
                "room": {"type": "string", "description": "Shared room name for cross-agent messaging", "default": ""},
                "target_bridge": {
                    "type": "string",
                    "description": (
                        "Target execution bridge alias (from devices.json / SWARM_BRIDGE_ALIASES) or full Gemini Bridge name. "
                        "Defaults to Swarm_Task_Hub for cloud wakes so the worker can run ./swarmctl on nas. "
                        "IMPORTANT: never tell the cloud worker 'do not use any bridge' or cite local MCP tool names."
                    ),
                    "default": "Swarm_Task_Hub",
                },
                "persistent": {"type": "boolean", "description": "If true, instructs the new Task to create a Gmail Monitor for multi-turn reuse", "default": False},
                "s2e_mode": {"type": "boolean", "description": "If true, enables Swarm2End (S2E) review-gate mode on the spawned task", "default": False},
                "hop_count": {"type": "integer", "default": 0},
                "max_hops": {"type": "integer", "default": 3},
            },
            "required": ["lane", "title", "goal"],
        },
    },
    {
        "name": "swarm_create_task",
        "description": (
            "Create a task card on the shared Swarm Board. "
            "wake_mode='monitor' sends a self-only Gmail wakeup ([SWARM-<LANE>]) to an existing persistent cloud worker; "
            "wake_mode='spawn' emails gemini@google.com to create a brand-new cloud Task; "
            "wake_mode='none' creates a local-only card for local agy/Codex subagents."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "lane": {"type": "string", "description": "Target worker lane: research, workspace, ops, deep, local, or custom"},
                "title": {"type": "string"},
                "goal": {"type": "string"},
                "payload": {"type": "string", "default": ""},
                "input_ref": {"type": "string", "default": ""},
                "project": {"type": "string", "default": ""},
                "room": {"type": "string", "default": ""},
                "target_bridge": {
                    "type": "string",
                    "description": (
                        "Target execution bridge alias (from devices.json / SWARM_BRIDGE_ALIASES) or full Gemini Bridge name. "
                        "Defaults to Swarm_Task_Hub for cloud wakes so the worker can run ./swarmctl on nas."
                    ),
                    "default": "Swarm_Task_Hub",
                },
                "priority": {"type": "integer", "default": 0},
                "created_by": {"type": "string", "default": "agy"},
                "wake_mode": {"type": "string", "enum": ["monitor", "spawn", "none"], "default": "monitor"},
                "wake": {"type": "boolean", "description": "Override env default to force or skip wakeup"},
                "s2e_mode": {"type": "boolean", "description": "If true, enables Swarm2End (S2E) review-gate mode", "default": False},
                "hop_count": {"type": "integer", "default": 0},
                "max_hops": {"type": "integer", "default": 3},
                "parent_task_id": {"type": "string"},
            },
            "required": ["lane", "title", "goal"],
        },
    },
    {
        "name": "swarm_wait_task",
        "description": "Poll a task until it finishes (done/review/blocked/failed/cancelled) or times out (max 300s).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "timeout_seconds": {"type": "number", "default": 120},
                "poll_interval": {"type": "number", "default": 2},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "swarm_get_task",
        "description": "Fetch full details, output_ref, result_summary, and event history for one task_id.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "include_events": {"type": "boolean", "default": True},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "swarm_retry_wake",
        "description": "Re-send the wakeup or spawn email for an existing task whose previous wake failed or timed out.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "wake_mode": {"type": "string", "enum": ["monitor", "spawn"]},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "swarm_list_board",
        "description": "List tasks on the Swarm Board (auto-reclaiming expired leases first; hides archived tasks by default).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "lane": {"type": "string"},
                "status": {"type": "string"},
                "project": {"type": "string"},
                "include_archived": {"type": "boolean", "default": False},
                "limit": {"type": "integer", "default": 30},
            },
        },
    },
    {
        "name": "swarm_cancel_task",
        "description": "Cancel a task on the board and release any active lease.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "actor": {"type": "string", "default": "agy"},
                "reason": {"type": "string", "default": ""},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "swarm_archive_tasks",
        "description": "Archive terminal tasks (done/failed/cancelled) off the active board view.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "lane": {"type": "string"},
                "project": {"type": "string"},
                "older_than_hours": {"type": "number"},
            },
        },
    },
    {
        "name": "swarm_claim_task",
        "description": "Atomically claim the next available todo task in a lane with a lease.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "lane": {"type": "string"},
                "owner": {"type": "string", "description": "Worker identifier, e.g. agy-local-1"},
                "lease_seconds": {"type": "integer", "default": 600},
                "task_id": {"type": "string"},
            },
            "required": ["owner"],
        },
    },
    {
        "name": "swarm_heartbeat_task",
        "description": "Extend the lease of an active claimed task.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "owner": {"type": "string"},
                "lease_seconds": {"type": "integer", "default": 600},
                "note": {"type": "string", "default": ""},
            },
            "required": ["task_id", "owner"],
        },
    },
    {
        "name": "swarm_finish_task",
        "description": "Mark a task as done, review, blocked, failed, or cancelled and record output_ref + summary.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "owner": {"type": "string"},
                "status": {
                    "type": "string",
                    "enum": ["done", "review", "blocked", "failed", "cancelled", "todo"],
                    "default": "done",
                },
                "result_summary": {"type": "string", "default": ""},
                "output_ref": {"type": "string"},
                "note": {"type": "string", "default": ""},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "swarm_post_message",
        "description": (
            "Post a message into a shared project/task room on the board for cross-agent communication. "
            "Optionally set target_lane + wake=true to ping a persistent cloud worker via its Gmail Monitor."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "room": {"type": "string"},
                "sender": {"type": "string", "default": "agy"},
                "body": {"type": "string"},
                "target_lane": {"type": "string", "default": ""},
                "wake": {"type": "boolean", "default": False},
            },
            "required": ["room", "body"],
        },
    },
    {
        "name": "swarm_read_messages",
        "description": "Read messages from a shared project/task room (supports after_id cursor).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "room": {"type": "string"},
                "after_id": {"type": "integer", "default": 0},
                "limit": {"type": "integer", "default": 50},
            },
            "required": ["room"],
        },
    },
    {
        "name": "swarm_list_workers",
        "description": "List all registered cloud/local workers, their lanes, prefixes, status, completed task count, and aging flag.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "lane": {"type": "string"},
                "status": {"type": "string"},
            },
        },
    },
    {
        "name": "swarm_retire_worker",
        "description": "Gracefully retire a persistent worker by marking it retiring and sending a SHUTDOWN email so the cloud Task disables its own Gmail Monitor and confirms stopped.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "worker_id": {"type": "string"},
                "reason": {"type": "string", "default": ""},
                "force_stop": {"type": "boolean", "default": False},
            },
            "required": ["worker_id"],
        },
    },
    {
        "name": "swarm_rotate_worker",
        "description": "Retire an aging persistent worker and spawn a fresh replacement on the same lane and room for seamless context handoff.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "worker_id": {"type": "string"},
                "title": {"type": "string", "default": ""},
                "goal": {"type": "string", "default": ""},
                "worker_prompt": {"type": "string", "default": ""},
                "reason": {"type": "string", "default": "context rotation"},
                "created_by": {"type": "string", "default": "agy"},
            },
            "required": ["worker_id"],
        },
    },
    {
        "name": "swarm_get_quota",
        "description": (
            "Return local 1h/5h/7d cloud dispatch stats, active persistent worker count, "
            "and the latest reported Gemini account 5h/weekly quota snapshot (if pushed via POST /quota or swarm_set_quota)."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "swarm_set_quota",
        "description": "Record a Gemini account 5h/weekly quota snapshot (e.g. from user report or browser extension).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "five_hour_pct": {"type": "number", "description": "5-hour window usage percentage (0-100)"},
                "five_hour_reset": {"type": "string", "description": "Time until 5h reset, e.g. 1h33m"},
                "weekly_pct": {"type": "number", "description": "Weekly usage percentage (0-100)"},
                "weekly_reset": {"type": "string", "description": "Time until weekly reset, e.g. 4d16h"},
                "plan": {"type": "string", "default": ""},
                "source": {"type": "string", "default": "mcp"},
                "note": {"type": "string", "default": ""},
            },
        },
    },
]


def _call_tool(board: SwarmBoard, name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name == "swarm_spawn_cloud_agent":
        lane = args["lane"]
        persistent = bool(args.get("persistent", False))
        tb = normalize_bridge_name(args.get("target_bridge", "")) or DEFAULT_BOARD_BRIDGE
        worker = board.register_worker(
            lane=lane,
            prefix=lane_prefix(lane),
            project=args.get("project", ""),
            room=args.get("room", ""),
            kind="cloud",
            persistent=persistent,
            prompt_summary=args.get("worker_prompt") or args["goal"],
            target_bridge=tb,
        )
        task = board.create_task(
            lane=lane,
            title=args["title"],
            goal=args["goal"],
            payload=args.get("payload", ""),
            input_ref=args.get("input_ref", ""),
            created_by=args.get("created_by", "agy"),
            project=args.get("project", ""),
            room=worker["room"],
            wake_mode="spawn",
            hop_count=int(args.get("hop_count", 0)),
            max_hops=int(args.get("max_hops", 3)),
            target_bridge=tb,
            s2e_mode=bool(args.get("s2e_mode", False)),
        )
        w_status, w_detail = maybe_wake_task(
            board,
            task,
            force_wake=True,
            wake_mode="spawn",
            persistent=persistent,
            worker_id=worker["worker_id"],
            worker_prompt=args.get("worker_prompt", ""),
        )
        task = board.record_wake_result(task["task_id"], w_status, w_detail)
        return {"worker": worker, "task": task, "should_wait": task["wake_status"] == "sent"}

    if name == "swarm_create_task":
        wake_mode = args.get("wake_mode", "monitor")
        raw_tb = args.get("target_bridge", "")
        tb = normalize_bridge_name(raw_tb) if raw_tb else ("" if wake_mode == "none" else DEFAULT_BOARD_BRIDGE)
        task = board.create_task(
            lane=args["lane"],
            title=args["title"],
            goal=args["goal"],
            payload=args.get("payload", ""),
            input_ref=args.get("input_ref", ""),
            priority=int(args.get("priority", 0)),
            created_by=args.get("created_by", "agy"),
            project=args.get("project", ""),
            room=args.get("room", ""),
            wake_mode=wake_mode,
            hop_count=int(args.get("hop_count", 0)),
            max_hops=int(args.get("max_hops", 3)),
            parent_task_id=args.get("parent_task_id"),
            target_bridge=tb,
            s2e_mode=bool(args.get("s2e_mode", False)),
        )
        w_status, w_detail = maybe_wake_task(
            board,
            task,
            force_wake=args.get("wake"),
            wake_mode=wake_mode,
        )
        task = board.record_wake_result(task["task_id"], w_status, w_detail)
        return {**task, "should_wait": task["wake_status"] == "sent"}

    if name == "swarm_retry_wake":
        task = retry_wake_task(board, args["task_id"], wake_mode=args.get("wake_mode"))
        return {**task, "should_wait": task["wake_status"] == "sent"}

    if name == "swarm_wait_task":
        try:
            t_sec = max(0.5, min(300.0, float(args.get("timeout_seconds", 120))))
            p_sec = max(0.5, min(30.0, float(args.get("poll_interval", 2))))
        except (TypeError, ValueError):
            raise ValueError("timeout_seconds and poll_interval must be numbers")
        return board.wait_task(
            args["task_id"],
            timeout_seconds=t_sec,
            poll_interval=p_sec,
        )

    if name == "swarm_get_task":
        return board.get_task(args["task_id"], include_events=bool(args.get("include_events", True)))

    if name == "swarm_list_board":
        try:
            lim = max(1, min(500, int(args.get("limit", 30))))
        except (TypeError, ValueError):
            raise ValueError("limit must be an integer")
        return board.list_board(
            lane=args.get("lane"),
            status=args.get("status"),
            project=args.get("project"),
            include_archived=bool(args.get("include_archived", False)),
            limit=lim,
        )

    if name == "swarm_cancel_task":
        return board.cancel_task(
            args["task_id"],
            actor=args.get("actor", "agy"),
            reason=args.get("reason", ""),
        )

    if name == "swarm_archive_tasks":
        return board.archive_tasks(
            task_id=args.get("task_id"),
            lane=args.get("lane"),
            project=args.get("project"),
            older_than_hours=args.get("older_than_hours"),
        )

    if name == "swarm_claim_task":
        task = board.claim_task(
            lane=args.get("lane"),
            owner=args["owner"],
            lease_seconds=int(args.get("lease_seconds", 600)),
            task_id=args.get("task_id"),
        )
        return {"claimed": task is not None, "task": task}

    if name == "swarm_heartbeat_task":
        return board.heartbeat_task(
            task_id=args["task_id"],
            owner=args["owner"],
            lease_seconds=int(args.get("lease_seconds", 600)),
            note=args.get("note", ""),
        )

    if name == "swarm_finish_task":
        return board.update_task(
            task_id=args["task_id"],
            status=args.get("status", "done"),
            owner=args.get("owner"),
            output_ref=args.get("output_ref"),
            result_summary=args.get("result_summary"),
            note=args.get("note", ""),
        )

    if name == "swarm_post_message":
        msg = board.post_message(
            room=args["room"],
            sender=args.get("sender", "agy"),
            body=args["body"],
            target_lane=args.get("target_lane", ""),
        )
        w_status, w_detail = ("skipped", "wake not requested")
        if args.get("wake") and args.get("target_lane"):
            w_status, w_detail = maybe_wake_room_message(
                board,
                msg,
                target_lane=args["target_lane"],
                force_wake=True,
            )
        return {"message": msg, "wake_status": w_status, "wake_detail": w_detail}

    if name == "swarm_read_messages":
        try:
            after_id = max(0, int(args.get("after_id", 0)))
            lim = max(1, min(500, int(args.get("limit", 50))))
        except (TypeError, ValueError):
            raise ValueError("after_id and limit must be integers")
        msgs = board.read_messages(
            room=args["room"],
            after_id=after_id,
            limit=lim,
        )
        return {"room": args["room"], "messages": msgs}

    if name == "swarm_list_workers":
        return {"workers": board.list_workers(lane=args.get("lane"), status=args.get("status"))}

    if name == "swarm_retire_worker":
        return retire_worker(
            board,
            args["worker_id"],
            reason=args.get("reason", ""),
            force_stop=bool(args.get("force_stop", False)),
        )

    if name == "swarm_rotate_worker":
        return rotate_worker(
            board,
            args["worker_id"],
            title=args.get("title", ""),
            goal=args.get("goal", ""),
            worker_prompt=args.get("worker_prompt", ""),
            reason=args.get("reason", "context rotation"),
            created_by=args.get("created_by", "agy"),
        )

    if name == "swarm_get_quota":
        return board.get_quota_status(hourly_limit=max_wakes_per_hour())

    if name == "swarm_set_quota":
        board.set_quota_snapshot(
            five_hour_pct=args.get("five_hour_pct"),
            five_hour_reset=args.get("five_hour_reset", ""),
            weekly_pct=args.get("weekly_pct"),
            weekly_reset=args.get("weekly_reset", ""),
            plan=args.get("plan", ""),
            source=args.get("source", "mcp"),
            note=args.get("note", ""),
        )
        return board.get_quota_status(hourly_limit=max_wakes_per_hour())

    raise KeyError(f"Unknown tool: {name}")


def _write_message(msg: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(msg, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def handle_request(board: SwarmBoard, req: Any) -> dict[str, Any] | None:
    if not isinstance(req, dict):
        return {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32600, "message": "Invalid Request: expected JSON object"},
        }
    method = req.get("method")
    req_id = req.get("id")
    raw_params = req.get("params")
    if raw_params is not None and not isinstance(raw_params, dict):
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32602, "message": "Invalid params: expected object"},
        }
    params = raw_params or {}

    if req_id is None:
        return None

    if method == "initialize":
        client_proto = str(params.get("protocolVersion") or PROTOCOL_VERSION)
        proto = client_proto if client_proto in _SUPPORTED_PROTOCOLS else PROTOCOL_VERSION
        server_info: dict[str, Any] = {"name": "swarm-board", "version": __version__}
        icons = _server_icons()
        if icons:
            server_info["icons"] = icons
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": proto,
                "capabilities": {"tools": {}},
                "serverInfo": server_info,
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}

    if method == "tools/call":
        tool_name = params.get("name", "")
        raw_args = params.get("arguments")
        if raw_args is not None and not isinstance(raw_args, dict):
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": "Invalid params: arguments must be an object"},
            }
        tool_args = raw_args or {}
        try:
            payload = _call_tool(board, tool_name, tool_args)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
                    "isError": False,
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"{type(exc).__name__}: {exc}"}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def serve_stdio(db_path: str | None = None) -> int:
    board = SwarmBoard(db_path)
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            _write_message(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                }
            )
            continue

        resp = handle_request(board, req)
        if resp is not None:
            _write_message(resp)
    return 0


if __name__ == "__main__":
    raise SystemExit(serve_stdio())
