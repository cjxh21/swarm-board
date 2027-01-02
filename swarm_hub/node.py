"""Lightweight cross-platform device node (`hubctl node`) supporting both `push` (HTTP RPC) and `pull` (outbound NAT-traversal long-poll)."""

from __future__ import annotations

import json
import os
import platform
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Iterable

from .device_ops import DEFAULT_CAPABILITIES, PathEscapeError, dispatch_device_tool
from .security import constant_time_eq, normalize_roots


def _extract_bearer(headers: Any) -> str | None:
    auth = headers.get("Authorization") or headers.get("authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip() or None
    return headers.get("X-Device-Key") or headers.get("x-device-key") or None


class DeviceNodeServer:
    """Device node exposing local dev tools confined to `allowed_roots` with Hub auto-registration and graceful unregister."""

    def __init__(
        self,
        *,
        device_id: str,
        roots: Iterable[str],
        mode: str = "push",
        host: str = "127.0.0.1",
        port: int = 0,
        hub_url: str | None = None,
        advertise_url: str | None = None,
        device_key: str | None = None,
        register_token: str | None = None,
        description: str = "",
        heartbeat_interval: float = 15.0,
        poll_timeout: float = 10.0,
        heartbeat_file: str | None = None,
        max_consecutive_failures: int = 20,
        max_offline_seconds: float = 180.0,
        rpc_workers: int = 4,
    ) -> None:
        self.device_id = device_id
        self.roots = [str(p) for p in normalize_roots(roots)]
        self.mode = mode.strip().lower()
        if self.mode not in {"push", "pull"}:
            raise ValueError(f"Unsupported node mode '{mode}' (expected 'push' or 'pull')")
        self.host = host
        self.port = int(port)
        self.hub_url = hub_url.rstrip("/") if hub_url else None
        if self.mode == "pull" and not self.hub_url:
            raise ValueError("pull mode requires --hub-url")
        self.advertise_url = advertise_url.rstrip("/") if advertise_url else None
        self.device_key = device_key or None
        self.register_token = register_token or None
        self.description = description
        self.heartbeat_interval = max(1.0, float(heartbeat_interval))
        self.poll_timeout = max(0.5, min(25.0, float(poll_timeout)))
        self.heartbeat_file = Path(heartbeat_file).expanduser() if heartbeat_file else None
        self.max_consecutive_failures = max(3, int(max_consecutive_failures))
        self.max_offline_seconds = max(30.0, float(max_offline_seconds))
        self._last_ok_at: float = time.time()
        self._last_register_ok_at: float = 0.0
        self._rpc_pool: ThreadPoolExecutor | None = (
            ThreadPoolExecutor(max_workers=max(1, int(rpc_workers)), thread_name_prefix=f"rpc-{device_id}")
            if self.mode == "pull"
            else None
        )
        self._hb_lock = threading.Lock()
        self.platform_info = f"{platform.system()} {platform.release()} ({platform.machine()})"
        self._stop_event = threading.Event()
        self._stopped = False
        self._exit_code = 0
        self._hb_thread: threading.Thread | None = None
        self._poll_thread: threading.Thread | None = None
        self._thread: threading.Thread | None = None
        self._server: ThreadingHTTPServer | None = None
        self.actual_port: int = 0
        if self.mode == "push":
            self._server = self._build_server()
            self.actual_port = self._server.server_address[1]

    def _log(self, msg: str) -> None:
        ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        print(f"[{ts}] [hub-node:{self.device_id}] {msg}", flush=True)

    def _write_heartbeat(self, *, event: str = "poll") -> None:
        if not self.heartbeat_file:
            return
        with self._hb_lock:
            now = time.time()
            payload = {
                "device": self.device_id,
                "pid": os.getpid(),
                "mode": self.mode,
                "event": event,
                "last_ok_at": now,
                "last_ok_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
                "last_register_ok_at": self._last_register_ok_at,
            }
            try:
                self.heartbeat_file.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.heartbeat_file.with_suffix(self.heartbeat_file.suffix + ".tmp")
                tmp.write_text(json.dumps(payload), encoding="utf-8")
                os.replace(tmp, self.heartbeat_file)
            except OSError:
                pass

    @property
    def url(self) -> str:
        if self.mode == "pull":
            return ""
        if self.advertise_url:
            return self.advertise_url
        display_host = "127.0.0.1" if self.host in {"0.0.0.0", "::"} else self.host
        return f"http://{display_host}:{self.actual_port}"

    def _execute_rpc(self, tool: str, args: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if not tool:
            return 400, {"ok": False, "error": "missing_tool"}
        try:
            result = dispatch_device_tool(self.roots, tool, args)
            return 200, {"ok": True, "device": self.device_id, "result": result}
        except PathEscapeError as exc:
            return 403, {"ok": False, "error": "path_out_of_bounds", "message": str(exc)}
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError) as exc:
            return 404, {"ok": False, "error": "path_error", "message": str(exc)}
        except ValueError as exc:
            return 400, {"ok": False, "error": "invalid_argument", "message": str(exc)}
        except Exception as exc:  # noqa: BLE001
            return 500, {"ok": False, "error": "tool_error", "message": str(exc)}

    def _build_server(self) -> ThreadingHTTPServer:
        node = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json(self, code: int, payload: dict[str, Any]) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:  # noqa: N802
                if self.path.split("?", 1)[0] == "/health":
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "device": node.device_id,
                            "platform": node.platform_info,
                            "capabilities": DEFAULT_CAPABILITIES,
                            "roots": node.roots,
                        },
                    )
                    return
                self._send_json(404, {"ok": False, "error": "not_found"})

            def do_POST(self) -> None:  # noqa: N802
                if self.path.split("?", 1)[0] != "/rpc":
                    self._send_json(404, {"ok": False, "error": "not_found"})
                    return

                if node.device_key:
                    provided = _extract_bearer(self.headers)
                    if not constant_time_eq(provided, node.device_key):
                        self._send_json(
                            403,
                            {
                                "ok": False,
                                "error": "device_key_mismatch",
                                "message": f"Invalid node token for device '{node.device_id}'",
                            },
                        )
                        return

                length = int(self.headers.get("Content-Length", "0") or 0)
                body = self.rfile.read(length).decode("utf-8", errors="replace") if length > 0 else "{}"
                try:
                    req = json.loads(body)
                except json.JSONDecodeError as exc:
                    self._send_json(400, {"ok": False, "error": "invalid_json", "message": str(exc)})
                    return

                code, resp = node._execute_rpc(str(req.get("tool", "")).strip(), req.get("arguments") or {})
                self._send_json(code, resp)

        return ThreadingHTTPServer((self.host, self.port), Handler)

    def _hub_post(self, path: str, payload: dict[str, Any], *, timeout: float = 15.0) -> tuple[bool, int, dict[str, Any]]:
        if not self.hub_url:
            return True, 200, {"ok": True}
        headers = {"Content-Type": "application/json", "User-Agent": "swarm-hub-node/0.5"}
        token = self.register_token or self.device_key
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(
            f"{self.hub_url}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return (200 <= resp.status < 300), resp.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
            try:
                data = json.loads(raw) if raw else {"error": str(exc)}
            except json.JSONDecodeError:
                data = {"error": raw or str(exc)}
            return False, exc.code, data
        except Exception as exc:  # noqa: BLE001
            return False, 0, {"error": str(exc)}

    def register_once(self) -> tuple[bool, str]:
        if not self.hub_url:
            return True, "no_hub_url"
        payload: dict[str, Any] = {
            "device": self.device_id,
            "url": self.url,
            "transport": self.mode,
            "capabilities": DEFAULT_CAPABILITIES,
            "platform": self.platform_info,
            "roots": self.roots,
            "description": self.description,
        }
        if self.device_key:
            payload["device_key"] = self.device_key
            payload["node_token"] = self.device_key
        ok, code, data = self._hub_post("/register", payload, timeout=10.0)
        if ok:
            self._last_register_ok_at = time.time()
            self._last_ok_at = self._last_register_ok_at
            self._write_heartbeat(event="register")
        return ok, (json.dumps(data, ensure_ascii=False) if ok else f"HTTP {code}: {data}")

    def unregister_once(self) -> tuple[bool, str]:
        if not self.hub_url:
            return True, "no_hub_url"
        ok, code, data = self._hub_post("/unregister", {"device": self.device_id}, timeout=5.0)
        return ok, (json.dumps(data, ensure_ascii=False) if ok else f"HTTP {code}: {data}")

    def _heartbeat_loop(self) -> None:
        while not self._stop_event.wait(self.heartbeat_interval):
            ok, detail = self.register_once()
            if not ok:
                self._log(f"heartbeat register warning: {detail}")

    def _submit_result_with_retry(self, call_id: str, rpc_payload: dict[str, Any]) -> None:
        delays = (0.5, 1.5, 3.0)
        for attempt in range(len(delays) + 1):
            if self._stop_event.is_set():
                return
            ok, code, data = self._hub_post(
                "/rpc/result",
                {"device": self.device_id, "call_id": call_id, "payload": rpc_payload},
                timeout=12.0,
            )
            if ok:
                return
            if code == 404:
                self._log(f"rpc result dropped (call_id={call_id} expired/unknown): {data}")
                return
            if attempt < len(delays):
                self._log(f"rpc result retry {attempt + 1} (call_id={call_id}, http={code}): {data}")
                if self._stop_event.wait(delays[attempt]):
                    return
            else:
                self._log(f"rpc result FAILED permanently (call_id={call_id}, http={code}): {data}")

    def _run_rpc_async(self, call_id: str, tool: str, args: dict[str, Any]) -> None:
        try:
            status_code, rpc_payload = self._execute_rpc(tool, args)
            rpc_payload["status"] = status_code
        except Exception as exc:  # noqa: BLE001
            self._log(f"rpc worker crash (call_id={call_id}, tool={tool}): {exc}")
            rpc_payload = {"ok": False, "error": "tool_error", "message": str(exc), "status": 500}
        self._submit_result_with_retry(call_id, rpc_payload)

    def _pull_loop(self) -> None:
        consecutive_failures = 0
        self._last_ok_at = time.time()
        self._write_heartbeat(event="pull_start")
        while not self._stop_event.is_set():
            ok, code, data = self._hub_post(
                "/rpc/poll",
                {"device": self.device_id, "timeout_seconds": self.poll_timeout},
                timeout=self.poll_timeout + 10.0,
            )
            if not ok:
                consecutive_failures += 1
                offline_for = time.time() - self._last_ok_at
                backoff = min(15.0, float(2 ** min(consecutive_failures - 1, 4)))
                self._log(
                    f"poll error #{consecutive_failures} (http={code}, offline={offline_for:.0f}s, retry={backoff:.1f}s): {data}"
                )
                if code == 404 and not self._stop_event.is_set():
                    reg_ok, reg_detail = self.register_once()
                    if reg_ok:
                        self._log("re-registered after 404")
                        consecutive_failures = 0
                        continue
                    self._log(f"re-register failed: {reg_detail}")
                if consecutive_failures >= self.max_consecutive_failures or offline_for >= self.max_offline_seconds:
                    self._log(
                        f"FATAL: exceeding failure/offline threshold "
                        f"(failures={consecutive_failures}/{self.max_consecutive_failures}, "
                        f"offline={offline_for:.0f}s/{self.max_offline_seconds:.0f}s); exiting for watchdog restart"
                    )
                    self._exit_code = 1
                    self._stop_event.set()
                    break
                if self._stop_event.wait(backoff):
                    break
                continue

            if consecutive_failures > 0:
                self._log(f"poll recovered after {consecutive_failures} failures")
            consecutive_failures = 0
            self._last_ok_at = time.time()
            self._write_heartbeat(event="poll_ok")

            call = data.get("call")
            if not isinstance(call, dict):
                continue
            call_id = str(call.get("call_id", "")).strip()
            tool = str(call.get("tool", "")).strip()
            args = call.get("arguments") if isinstance(call.get("arguments"), dict) else {}
            if self._rpc_pool is not None:
                self._rpc_pool.submit(self._run_rpc_async, call_id, tool, args)
            else:
                self._run_rpc_async(call_id, tool, args)

    def request_stop(self) -> None:
        """Signal-safe stop trigger: performs no blocking network or lock I/O."""
        self._stop_event.set()

    def start_background(self) -> None:
        self._stop_event.clear()
        self._stopped = False
        if self.mode == "push" and self._server is not None:
            self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
            self._thread.start()
        if self.hub_url:
            self.register_once()
            if self.mode == "pull":
                self._poll_thread = threading.Thread(target=self._pull_loop, daemon=True)
                self._poll_thread.start()
            else:
                self._hb_thread = threading.Thread(target=self._heartbeat_loop, daemon=True)
                self._hb_thread.start()

    def serve_forever(self) -> int:
        self._stop_event.clear()
        self._stopped = False
        self._exit_code = 0
        if self.hub_url:
            ok, detail = self.register_once()
            if not ok:
                self._log(f"initial register warning: {detail}")
        try:
            if self.mode == "pull":
                self._pull_loop()
            else:
                self._hb_thread = threading.Thread(target=self._heartbeat_loop, daemon=True)
                self._hb_thread.start()
                if self._server is not None:
                    self._server.serve_forever()
        finally:
            self.stop()
        return self._exit_code

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        self._stop_event.set()
        if self._rpc_pool is not None:
            try:
                self._rpc_pool.shutdown(wait=False, cancel_futures=True)
            except Exception:  # noqa: BLE001
                pass
        if self.hub_url and self._exit_code == 0:
            self.unregister_once()
        if self._server is not None:
            try:
                self._server.shutdown()
                self._server.server_close()
            except Exception:  # noqa: BLE001
                pass
