"""Zero-dependency Streamable HTTP MCP server + Antigravity-style Web Dashboard for multi-device sharing.

Endpoints:
  - GET  /                    : Web Dashboard UI (HTML; returns JSON health if Accept: application/json without text/html)
  - GET  /ui                  : Web Dashboard UI (HTML)
  - GET  /icon.png            : Swarm Board 256x256 PNG mascot logo
  - GET  /favicon.ico         : Swarm Board multi-size ICO favicon
  - GET  /health              : liveness + board summary (no auth required)
  - GET  /quota               : local wake counters + Gemini account quota snapshot
  - GET  /api/board           : full dashboard snapshot (tasks, counts, workers, quota)
  - GET  /api/tasks/<id>      : single task detail + events + room messages
  - POST /api/tasks           : create or spawn a task card from the Web UI
  - POST /api/tasks/<id>/s2e  : toggle S2E (Swarm2End) review mode
  - POST /api/tasks/<id>/retry-wake : re-send wake/spawn email
  - POST /api/tasks/<id>/cancel     : cancel a task
  - POST /api/tasks/archive   : archive terminal tasks
  - POST /api/messages        : post a room message (optionally waking a lane)
  - POST /api/workers/<id>/retire   : gracefully retire a persistent worker
  - POST /mcp                 : JSON-RPC 2.0 MCP endpoint (reuses mcp_server.handle_request)
                                Optional Bearer token auth via SWARM_HTTP_TOKEN.
"""

from __future__ import annotations

import argparse
import hmac
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from . import __version__
from .db import SwarmBoard
from .mcp_server import handle_request
from .watchdog import SwarmWatchdog
from .wake import (
    DEFAULT_BOARD_BRIDGE,
    board_bridge_name,
    lane_prefix,
    load_dotenv,
    max_wakes_per_hour,
    maybe_wake_room_message,
    maybe_wake_task,
    normalize_bridge_name,
    retire_worker,
    retry_wake_task,
)

DEFAULT_HTTP_HOST = "127.0.0.1"
DEFAULT_HTTP_PORT = 17630
STATIC_DIR = Path(__file__).resolve().parent / "static"
MAX_MCP_BATCH = 20
_RESERVED_SENDERS = {"system", "s2e-gate"}


def _read_static(filename: str) -> bytes | None:
    base = STATIC_DIR.resolve()
    target = (base / filename).resolve()
    if not target.is_relative_to(base):
        return None
    try:
        return target.read_bytes()
    except OSError:
        return None


def _configured_cors_origins() -> set[str]:
    raw = os.environ.get("SWARM_CORS_ORIGINS", "").strip()
    if not raw:
        return set()
    return {item.strip().rstrip("/") for item in raw.split(",") if item.strip()}


def _is_loopback_host(host: str) -> bool:
    h = (host or "").strip().lower()
    return h in {"127.0.0.1", "::1", "localhost"}


def _opt_str(body: dict[str, Any], key: str, *, default: str = "", max_len: int = 65536) -> str:
    val = body.get(key)
    if val is None:
        return default
    if not isinstance(val, str):
        raise ValueError(f"Field '{key}' must be a string")
    if len(val) > max_len:
        raise ValueError(f"Field '{key}' exceeds max length {max_len}")
    return val


def _validate_pct(val: Any, name: str) -> float | None:
    if val is None:
        return None
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"Field '{name}' must be a number between 0 and 100")
    f = float(val)
    if f < 0.0 or f > 100.0:
        raise ValueError(f"Field '{name}' must be between 0 and 100")
    return f


def _make_handler(
    board: SwarmBoard,
    token: str,
    watchdog: SwarmWatchdog | None = None,
) -> type[BaseHTTPRequestHandler]:
    class SwarmMcpHttpHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 30

        def log_message(self, fmt: str, *args: Any) -> None:
            sys.stderr.write(f"[swarm-http] {self.address_string()} - {fmt % args}\n")

        def _send_cors_headers(self) -> None:
            allowed = _configured_cors_origins()
            origin = (self.headers.get("Origin") or "").strip().rstrip("/")
            if "*" in allowed:
                self.send_header("Access-Control-Allow-Origin", "*")
            elif origin and origin in allowed:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization")

        def _check_origin_same_site(self) -> bool:
            origin = (self.headers.get("Origin") or "").strip().rstrip("/")
            if not origin:
                return True
            allowed = _configured_cors_origins()
            if "*" in allowed or origin in allowed:
                return True
            host = (self.headers.get("Host") or "").strip().lower()
            origin_host = urlparse(origin).netloc.lower()
            if host and origin_host == host:
                return True
            self._send_json(403, {"error": "Forbidden: cross-origin POST rejected"})
            return False

        def _send_bytes(
            self,
            code: int,
            raw: bytes,
            content_type: str,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            self.send_response(code)
            self._send_cors_headers()
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def _send_json(self, code: int, payload: Any, extra_headers: dict[str, str] | None = None) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(code, raw, "application/json; charset=utf-8", extra_headers=extra_headers)

        def _send_empty(self, code: int) -> None:
            self.send_response(code)
            self._send_cors_headers()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_OPTIONS(self) -> None:
            self._send_empty(204)

        def _check_auth(self) -> bool:
            if not token:
                return True
            auth = self.headers.get("Authorization", "").strip()
            if auth.lower().startswith("bearer "):
                provided = auth[7:].strip()
                if hmac.compare_digest(provided, token):
                    return True
            self._send_json(401, {"error": "Unauthorized: invalid or missing Bearer token"})
            return False

        def _read_json_body(self, *, allow_empty: bool = False, is_rest: bool = False) -> tuple[bool, Any]:
            te = (self.headers.get("Transfer-Encoding") or "").lower()
            if "chunked" in te:
                self._send_json(411, {"error": "Chunked transfer encoding is not supported"})
                return False, None
            try:
                content_len = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send_json(400, {"error": "Invalid Content-Length"})
                return False, None
            if content_len == 0 and allow_empty:
                return True, {}
            if content_len <= 0 or content_len > 4 * 1024 * 1024:
                self._send_json(400, {"error": "Request body missing or exceeds 4 MiB"})
                return False, None
            raw = self.rfile.read(content_len)
            try:
                return True, json.loads(raw.decode("utf-8"))
            except Exception:
                if is_rest:
                    self._send_json(400, {"error": "Invalid JSON body"})
                else:
                    self._send_json(
                        400,
                        {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
                    )
                return False, None

        def _serve_health(self) -> None:
            summary = board.list_board(limit=1)
            self._send_json(
                200,
                {
                    "ok": True,
                    "service": "swarm-board",
                    "version": __version__,
                    "board_bridge": board_bridge_name(),
                    "counts": summary.get("counts", {}),
                    "watchdog": watchdog.status() if watchdog else None,
                },
            )

        def _serve_dashboard_html(self) -> None:
            raw = _read_static("dashboard.html")
            if raw is None:
                self._serve_health()
                return
            self._send_bytes(
                200,
                raw,
                "text/html; charset=utf-8",
                extra_headers={"Cache-Control": "no-cache"},
            )

        def do_HEAD(self) -> None:
            path = urlparse(self.path).path
            if path in {"/icon.png", "/favicon.ico"}:
                filename = "icon.png" if path == "/icon.png" else "favicon.ico"
                ctype = "image/png" if path == "/icon.png" else "image/x-icon"
                raw = _read_static(filename)
                if raw is None:
                    self._send_empty(404)
                    return
                self.send_response(200)
                self._send_cors_headers()
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "public, max-age=86400")
                self.end_headers()
                return
            self._send_empty(405)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path == "/health":
                self._serve_health()
                return

            if path == "/":
                accept = (self.headers.get("Accept") or "").lower()
                if "application/json" in accept and "text/html" not in accept:
                    self._serve_health()
                    return
                self._serve_dashboard_html()
                return

            if path in {"/ui", "/ui/"}:
                self._serve_dashboard_html()
                return

            if path == "/icon.png":
                raw = _read_static("icon.png")
                if raw is None:
                    self._send_json(404, {"error": "icon.png not found"})
                    return
                self._send_bytes(200, raw, "image/png", extra_headers={"Cache-Control": "public, max-age=86400"})
                return

            if path == "/favicon.ico":
                raw = _read_static("favicon.ico")
                if raw is None:
                    self._send_json(404, {"error": "favicon.ico not found"})
                    return
                self._send_bytes(200, raw, "image/x-icon", extra_headers={"Cache-Control": "public, max-age=86400"})
                return

            if path.startswith("/avatars/") and path.endswith(".png"):
                fname = path[len("/avatars/"):]
                if "/" in fname or ".." in fname or not fname:
                    self._send_json(404, {"error": "avatar not found"})
                    return
                raw = _read_static(f"avatars/{fname}")
                if raw is None:
                    self._send_json(404, {"error": f"avatar {fname} not found"})
                    return
                self._send_bytes(200, raw, "image/png", extra_headers={"Cache-Control": "public, max-age=86400"})
                return

            if path in {"/quota", "/quota/"}:
                self._send_json(200, board.get_quota_status(hourly_limit=max_wakes_per_hour()))
                return

            if path == "/api/board":
                if not self._check_auth():
                    return
                inc_arch = (qs.get("include_archived", ["0"])[0] or "0").lower() in {"1", "true", "yes"}
                lane = qs.get("lane", [None])[0] or None
                status = qs.get("status", [None])[0] or None
                project = qs.get("project", [None])[0] or None
                try:
                    limit = max(1, min(500, int(qs.get("limit", ["200"])[0])))
                except ValueError:
                    limit = 200
                summary = board.list_board(
                    lane=lane,
                    status=status,
                    project=project,
                    include_archived=inc_arch,
                    limit=limit,
                )
                workers = board.list_workers()
                quota = board.get_quota_status(hourly_limit=max_wakes_per_hour())
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "version": __version__,
                        "board_bridge": board_bridge_name(),
                        **summary,
                        "workers": workers,
                        "quota": quota,
                        "watchdog": watchdog.status() if watchdog else None,
                    },
                )
                return

            if path == "/api/messages":
                if not self._check_auth():
                    return
                room = (qs.get("room", [""])[0] or "").strip() or None
                try:
                    limit = max(1, min(500, int(qs.get("limit", ["200"])[0])))
                except ValueError:
                    limit = 200
                messages = board.list_recent_messages(room=room, limit=limit)
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "room": room or "",
                        "messages": messages,
                    },
                )
                return

            if path.startswith("/api/tasks/"):
                if not self._check_auth():
                    return
                task_id = unquote(path[len("/api/tasks/"):]).strip("/")
                if not task_id or "/" in task_id:
                    self._send_json(404, {"error": f"Not found: {path}"})
                    return
                try:
                    full = board.get_task(task_id, include_events=True)
                except KeyError:
                    self._send_json(404, {"error": f"Task not found: {task_id}"})
                    return
                task_copy = dict(full)
                events = task_copy.pop("events", [])
                room = task_copy.get("room") or ""
                messages = board.read_messages(room=room, limit=100) if room else []
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "task": task_copy,
                        "events": events,
                        "messages": messages,
                    },
                )
                return

            self._send_json(404, {"error": f"Not found: {path}"})

        def do_POST(self) -> None:
            path = urlparse(self.path).path

            # Dashboard REST APIs
            if path.startswith("/api/"):
                if not self._check_origin_same_site():
                    return
                if not self._check_auth():
                    return
                ok, body = self._read_json_body(allow_empty=True, is_rest=True)
                if not ok:
                    return
                if not isinstance(body, dict):
                    self._send_json(400, {"error": "Payload must be a JSON object"})
                    return
                self._handle_api_post(path, body)
                return

            if path not in {"/mcp", "/mcp/", "/quota", "/quota/"}:
                self._send_json(404, {"error": f"Not found: {path}"})
                return
            if not self._check_auth():
                return

            ok, body = self._read_json_body(allow_empty=False)
            if not ok:
                return

            if path in {"/quota", "/quota/"}:
                if not isinstance(body, dict):
                    self._send_json(400, {"error": "Quota payload must be a JSON object"})
                    return
                try:
                    five_pct = _validate_pct(body.get("five_hour_pct"), "five_hour_pct")
                    week_pct = _validate_pct(body.get("weekly_pct"), "weekly_pct")
                    board.set_quota_snapshot(
                        five_hour_pct=five_pct,
                        five_hour_reset=_opt_str(body, "five_hour_reset", max_len=128),
                        weekly_pct=week_pct,
                        weekly_reset=_opt_str(body, "weekly_reset", max_len=128),
                        plan=_opt_str(body, "plan", max_len=128),
                        source=_opt_str(body, "source", default="http", max_len=64),
                        note=_opt_str(body, "note", max_len=512),
                    )
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                self._send_json(200, board.get_quota_status(hourly_limit=max_wakes_per_hour()))
                return

            if isinstance(body, list):
                if len(body) > MAX_MCP_BATCH:
                    self._send_json(
                        400,
                        {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": f"Batch exceeds {MAX_MCP_BATCH}"}},
                    )
                    return
                responses = []
                for item in body:
                    resp = handle_request(board, item)
                    if resp is not None:
                        responses.append(resp)
                if not responses:
                    self._send_empty(202)
                else:
                    self._send_json(200, responses)
                return

            if not isinstance(body, dict):
                self._send_json(
                    400,
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid JSON-RPC request"}},
                )
                return

            resp = handle_request(board, body)
            if resp is None:
                self._send_empty(202)
            else:
                self._send_json(200, resp)

        def _handle_api_post(self, path: str, body: dict[str, Any]) -> None:
            try:
                if path == "/api/tasks":
                    lane = _opt_str(body, "lane", max_len=128).strip()
                    title = _opt_str(body, "title", max_len=256).strip()
                    goal = _opt_str(body, "goal", max_len=65536).strip()
                    if not lane or not title or not goal:
                        self._send_json(400, {"error": "lane, title, and goal are required"})
                        return
                    wake_mode = str(body.get("wake_mode") or "spawn").strip()
                    if wake_mode not in {"spawn", "monitor", "none"}:
                        wake_mode = "spawn"
                    s2e_mode = bool(body.get("s2e_mode", False))
                    persistent = bool(body.get("persistent", False))
                    raw_tb = str(body.get("target_bridge", "")).strip()
                    tb = normalize_bridge_name(raw_tb) if raw_tb else ""
                    if wake_mode != "none" and not tb:
                        tb = board_bridge_name() or DEFAULT_BOARD_BRIDGE

                    if wake_mode == "spawn":
                        worker = board.register_worker(
                            lane=lane,
                            prefix=lane_prefix(lane),
                            project=str(body.get("project", "")),
                            room=str(body.get("room", "")),
                            kind="cloud",
                            persistent=persistent,
                            prompt_summary=str(body.get("worker_prompt") or goal),
                            target_bridge=tb,
                        )
                        task = board.create_task(
                            lane=lane,
                            title=title,
                            goal=goal,
                            payload=str(body.get("payload", "")),
                            input_ref=str(body.get("input_ref", "")),
                            created_by=str(body.get("created_by") or "web-ui"),
                            project=str(body.get("project", "")),
                            room=worker["room"],
                            wake_mode="spawn",
                            target_bridge=tb,
                            s2e_mode=s2e_mode,
                        )
                        w_status, w_detail = maybe_wake_task(
                            board,
                            task,
                            force_wake=True,
                            wake_mode="spawn",
                            persistent=persistent,
                            worker_id=worker["worker_id"],
                            worker_prompt=str(body.get("worker_prompt", "")),
                        )
                        task = board.record_wake_result(task["task_id"], w_status, w_detail)
                        self._send_json(200, {"ok": True, "worker": worker, "task": task})
                        return

                    task = board.create_task(
                        lane=lane,
                        title=title,
                        goal=goal,
                        payload=str(body.get("payload", "")),
                        input_ref=str(body.get("input_ref", "")),
                        created_by=str(body.get("created_by") or "web-ui"),
                        project=str(body.get("project", "")),
                        room=str(body.get("room", "")),
                        wake_mode=wake_mode,
                        target_bridge=tb,
                        s2e_mode=s2e_mode,
                    )
                    w_status, w_detail = maybe_wake_task(
                        board,
                        task,
                        force_wake=True if wake_mode == "monitor" else False,
                        wake_mode=wake_mode,
                    )
                    task = board.record_wake_result(task["task_id"], w_status, w_detail)
                    self._send_json(200, {"ok": True, "task": task})
                    return

                if path == "/api/tasks/archive":
                    res = board.archive_tasks(
                        task_id=body.get("task_id"),
                        lane=body.get("lane"),
                        project=body.get("project"),
                        older_than_hours=body.get("older_than_hours"),
                    )
                    self._send_json(200, {"ok": True, **res})
                    return

                if path == "/api/messages":
                    room = _opt_str(body, "room", max_len=128).strip()
                    msg_body = _opt_str(body, "body", max_len=65536).strip()
                    if not room or not msg_body:
                        self._send_json(400, {"error": "room and body are required"})
                        return
                    sender = _opt_str(body, "sender", default="user-ui", max_len=128).strip() or "user-ui"
                    if sender.lower() in _RESERVED_SENDERS:
                        sender = f"ui:{sender}"
                    target_lane = _opt_str(body, "target_lane", max_len=128).strip()
                    msg = board.post_message(room=room, sender=sender, body=msg_body, target_lane=target_lane)
                    w_status, w_detail = ("skipped", "wake not requested")
                    if body.get("wake") and target_lane:
                        w_status, w_detail = maybe_wake_room_message(
                            board, msg, target_lane=target_lane, force_wake=True
                        )
                    self._send_json(200, {"ok": True, "message": msg, "wake_status": w_status, "wake_detail": w_detail})
                    return

                if path.startswith("/api/tasks/"):
                    rest = path[len("/api/tasks/"):].strip("/")
                    parts = rest.split("/")
                    if len(parts) == 2:
                        task_id = unquote(parts[0])
                        action = parts[1]
                        if action == "s2e":
                            task = board.set_s2e_mode(task_id, bool(body.get("enabled", True)), actor="web-ui")
                            self._send_json(200, {"ok": True, "task": task})
                            return
                        if action == "retry-wake":
                            task = retry_wake_task(board, task_id, wake_mode=body.get("wake_mode"))
                            self._send_json(200, {"ok": True, "task": task})
                            return
                        if action == "cancel":
                            task = board.cancel_task(
                                task_id,
                                actor="web-ui",
                                reason=str(body.get("reason", "")),
                            )
                            self._send_json(200, {"ok": True, "task": task})
                            return

                if path.startswith("/api/workers/"):
                    rest = path[len("/api/workers/"):].strip("/")
                    parts = rest.split("/")
                    if len(parts) == 2 and parts[1] == "retire":
                        worker_id = unquote(parts[0])
                        res = retire_worker(
                            board,
                            worker_id,
                            reason=str(body.get("reason") or "retired from web dashboard"),
                            force_stop=bool(body.get("force_stop", False)),
                        )
                        self._send_json(200, {"ok": True, **res})
                        return

                self._send_json(404, {"error": f"Not found: {path}"})
            except KeyError as exc:
                self._send_json(404, {"error": str(exc)})
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
            except Exception as exc:
                sys.stderr.write(f"[swarm-http] unhandled error: {type(exc).__name__}: {exc}\n")
                self._send_json(500, {"error": "Internal server error"})

    return SwarmMcpHttpHandler


def create_http_server(
    board: SwarmBoard,
    *,
    host: str = DEFAULT_HTTP_HOST,
    port: int = DEFAULT_HTTP_PORT,
    token: str = "",
    watchdog: SwarmWatchdog | None = None,
) -> ThreadingHTTPServer:
    handler_cls = _make_handler(board, token, watchdog=watchdog)
    return ThreadingHTTPServer((host, port), handler_cls)


def serve_http(
    db_path: str | None = None,
    *,
    host: str | None = None,
    port: int | None = None,
    token: str | None = None,
) -> int:
    load_dotenv()
    bind_host = host or os.environ.get("SWARM_HTTP_HOST", DEFAULT_HTTP_HOST).strip() or DEFAULT_HTTP_HOST
    bind_port = int(port if port is not None else os.environ.get("SWARM_HTTP_PORT", str(DEFAULT_HTTP_PORT)))
    auth_token = token if token is not None else os.environ.get("SWARM_HTTP_TOKEN", "").strip()
    require_auth = os.environ.get("SWARM_REQUIRE_AUTH", "").strip().lower() in {"1", "true", "yes", "on"}
    if not auth_token and not _is_loopback_host(bind_host):
        if require_auth:
            raise SystemExit("Refusing to bind non-loopback host without SWARM_HTTP_TOKEN (SWARM_REQUIRE_AUTH=1)")
        sys.stderr.write(
            f"[swarm-http] SECURITY WARNING: binding {bind_host} without SWARM_HTTP_TOKEN; "
            "set SWARM_HTTP_TOKEN and SWARM_REQUIRE_AUTH=1 for authenticated access.\n"
        )
    board = SwarmBoard(db_path)
    watchdog = SwarmWatchdog(board)
    watchdog.start()
    server = create_http_server(board, host=bind_host, port=bind_port, token=auth_token, watchdog=watchdog)
    actual_port = server.server_address[1]
    auth_label = "bearer-token" if auth_token else "open-lan"
    sys.stderr.write(
        f"[swarm-http] swarm-board v{__version__} listening on http://{bind_host}:{actual_port}/ "
        f"(mcp=/mcp, ui=/ui, auth={auth_label}, board_bridge={board_bridge_name()}, "
        f"watchdog={'on' if watchdog.enabled else 'off'})\n"
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        watchdog.stop()
        server.server_close()
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="swarm-board-http", description="Swarm Board Streamable HTTP MCP + Web Dashboard Server")
    p.add_argument("--db", default=None)
    p.add_argument("--host", default=None)
    p.add_argument("--port", type=int, default=None)
    p.add_argument("--token", default=None)
    args = p.parse_args(argv)
    return serve_http(args.db, host=args.host, port=args.port, token=args.token)


if __name__ == "__main__":
    raise SystemExit(main())
