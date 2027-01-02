"""Lightweight 0-token @monitor watchdog for Swarm Board.

Runs as an optional background daemon thread inside ``swarm-board`` (on NAS).
- Consumes zero LLM tokens while the swarm is making progress.
- Periodically inspects active rooms with non-terminal tasks.
- When an active room goes completely silent past ``stall_timeout_sec``, posts a
  single deduplicated ``@monitor`` stall notice to the room board (with cooldown).
- Never takes over worker tasks or mutates code; deep-stall repair is handled
  separately.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from typing import Any

from .db import SwarmBoard
from .wake import is_s2e_mode, request_lead_handoff, send_monitor_lead_alert, send_s2e_stall_nudge

DEFAULT_WATCHDOG_INTERVAL_SEC = 60
DEFAULT_STALL_TIMEOUT_SEC = 900  # 15 minutes
DEFAULT_STALL_COOLDOWN_SEC = 1800  # 30 minutes
DEFAULT_S2E_STALL_TIMEOUT_SEC = 600  # 10 minutes
DEFAULT_LEAD_TTL_HOURS = 24  # 1 day max lifetime for a Lead session
DEFAULT_LEAD_HANDOFF_COOLDOWN_SEC = 3600  # 1 hour
ACTIVE_STATUSES = {"todo", "claimed", "review", "blocked"}
# Only alert on actively runnable/in-flight tasks; long-lived blocked cards should not spam.
ALERT_STATUSES = {"todo", "claimed", "review"}


def _env_int(name: str, default: int, *, minimum: int = 1) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default


def _env_bool(name: str, default: bool = True) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw not in {"0", "false", "no", "off"}


class SwarmWatchdog:
    """Zero-token stall detector that posts @monitor notices to silent active rooms."""

    def __init__(
        self,
        board: SwarmBoard,
        *,
        interval_sec: int | None = None,
        stall_timeout_sec: int | None = None,
        cooldown_sec: int | None = None,
        s2e_stall_timeout_sec: int | None = None,
        lead_ttl_sec: int | None = None,
        enabled: bool | None = None,
    ) -> None:
        self.board = board
        self.enabled = _env_bool("SWARM_WATCHDOG_ENABLED", True) if enabled is None else bool(enabled)
        self.interval_sec = (
            _env_int("SWARM_WATCHDOG_INTERVAL_SEC", DEFAULT_WATCHDOG_INTERVAL_SEC, minimum=5)
            if interval_sec is None
            else max(1, int(interval_sec))
        )
        self.stall_timeout_sec = (
            _env_int("SWARM_STALL_TIMEOUT_SEC", DEFAULT_STALL_TIMEOUT_SEC, minimum=30)
            if stall_timeout_sec is None
            else max(1, int(stall_timeout_sec))
        )
        self.cooldown_sec = (
            _env_int("SWARM_STALL_COOLDOWN_SEC", DEFAULT_STALL_COOLDOWN_SEC, minimum=60)
            if cooldown_sec is None
            else max(1, int(cooldown_sec))
        )
        self.s2e_stall_timeout_sec = (
            _env_int("SWARM_S2E_STALL_TIMEOUT_SEC", DEFAULT_S2E_STALL_TIMEOUT_SEC, minimum=30)
            if s2e_stall_timeout_sec is None
            else max(1, int(s2e_stall_timeout_sec))
        )
        self.lead_ttl_sec = (
            _env_int("SWARM_LEAD_TTL_HOURS", DEFAULT_LEAD_TTL_HOURS, minimum=1) * 3600
            if lead_ttl_sec is None
            else max(60, int(lead_ttl_sec))
        )
        self.lead_handoff_cooldown_sec = DEFAULT_LEAD_HANDOFF_COOLDOWN_SEC
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._last_alert_by_room: dict[str, float] = {}
        self._last_s2e_nudge_by_task: dict[str, float] = {}
        self._s2e_strikes: dict[str, int] = {}
        self._last_handoff_by_worker: dict[str, float] = {}
        self._last_tick_at: float | None = None
        self._alerts_sent: int = 0
        self._s2e_nudges_sent: int = 0
        self._lead_handoffs_sent: int = 0
        self._last_reclaimed: int = 0

    def start(self) -> None:
        if not self.enabled:
            return
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run_loop,
                name="swarm-watchdog",
                daemon=True,
            )
            self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)

    def _run_loop(self) -> None:
        while not self._stop_event.wait(self.interval_sec):
            try:
                self.tick()
            except Exception as exc:
                sys.stderr.write(f"[swarm-watchdog] tick error: {type(exc).__name__}: {exc}\n")

    def tick(self, *, now: float | None = None) -> dict[str, Any]:
        """Run one deterministic stall-check cycle across active rooms."""
        ts = time.time() if now is None else float(now)
        summary = self.board.list_board(include_archived=False, limit=300)
        reclaimed = int(summary.get("reclaimed_expired") or 0)
        tasks = summary.get("tasks") or []

        rooms: dict[str, list[dict[str, Any]]] = {}
        for task in tasks:
            status = str(task.get("status") or "").lower()
            if status not in ALERT_STATUSES:
                continue
            room = (task.get("room") or "").strip() or (task.get("project") or "").strip() or "default"
            rooms.setdefault(room, []).append(task)

        alerts: list[dict[str, Any]] = []
        for room, room_tasks in rooms.items():
            last_activity = 0.0
            for t in room_tasks:
                for key in ("updated_at", "created_at"):
                    val = float(t.get(key) or 0.0)
                    if val > last_activity:
                        last_activity = val

            messages = self.board.list_recent_messages(room=room, limit=50)
            last_monitor_msg_ts = 0.0
            for m in messages:
                msg_ts = float(m.get("created_at") or 0.0)
                sender = str(m.get("sender") or "").strip().lower()
                if sender in {"monitor", "@monitor"}:
                    if msg_ts > last_monitor_msg_ts:
                        last_monitor_msg_ts = msg_ts
                elif msg_ts > last_activity:
                    last_activity = msg_ts

            if last_activity <= 0:
                continue

            silent_sec = ts - last_activity
            if silent_sec < self.stall_timeout_sec:
                continue

            with self._lock:
                prev_alert = max(self._last_alert_by_room.get(room, 0.0), last_monitor_msg_ts)
                if prev_alert > 0 and (ts - prev_alert) < self.cooldown_sec:
                    continue
                self._last_alert_by_room[room] = ts

            status_counts: dict[str, int] = {}
            for t in room_tasks:
                st = str(t.get("status") or "todo")
                status_counts[st] = status_counts.get(st, 0) + 1
            counts_str = ", ".join(f"{k}:{v}" for k, v in sorted(status_counts.items()))
            task_ids = ", ".join(str(t.get("task_id") or "") for t in room_tasks[:6])
            if len(room_tasks) > 6:
                task_ids += f" (+{len(room_tasks) - 6})"
            silent_min = int(silent_sec // 60)

            body = (
                f"@lead [monitor] 房间 {room} 已静默 {silent_min} 分钟，"
                f"仍有 {len(room_tasks)} 个未完成任务（{counts_str}）：{task_ids}。"
            )
            w_status, w_detail = send_monitor_lead_alert(
                self.board,
                room,
                room_tasks,
                silent_min=silent_min,
                counts_str=counts_str,
            )
            if w_status == "sent":
                body += "（已发送邮件主动唤醒 Lead）"
            msg = self.board.post_message(
                room=room,
                sender="monitor",
                body=body,
                target_lane="lead",
            )
            alerts.append({"room": room, "silent_min": silent_min, "message_id": msg.get("id"), "wake_status": w_status, "wake_detail": w_detail})
            with self._lock:
                self._alerts_sent += 1

        # 2) S2E anti-stall enforcement: un-passed S2E parent with 0 active children & 0 active reviewers
        s2e_nudges: list[dict[str, Any]] = []
        active_workers = self.board.list_workers(status="active")
        for task in tasks:
            status = str(task.get("status") or "").lower()
            if status not in {"todo", "claimed"}:
                continue
            if (task.get("parent_task_id") or "").strip() or int(task.get("hop_count") or 0) > 0:
                continue
            if not is_s2e_mode(task):
                continue
            pid = task["task_id"]
            children = [c for c in tasks if (c.get("parent_task_id") or "").strip() == pid]
            if any(str(c.get("status") or "").lower() in ACTIVE_STATUSES for c in children):
                # Actively progressing or under review -> reset strike counter
                with self._lock:
                    self._s2e_strikes.pop(pid, None)
                continue

            last_ts = max(float(task.get("updated_at") or 0.0), float(task.get("created_at") or 0.0))
            for c in children:
                last_ts = max(last_ts, float(c.get("updated_at") or 0.0))
            room = (task.get("room") or "").strip() or "default"
            for m in self.board.list_recent_messages(room=room, limit=20):
                sender = str(m.get("sender") or "").strip().lower()
                if sender not in {"monitor", "@monitor"}:
                    last_ts = max(last_ts, float(m.get("created_at") or 0.0))

            if last_ts <= 0 or (ts - last_ts) < self.s2e_stall_timeout_sec:
                continue

            with self._lock:
                prev_nudge = self._last_s2e_nudge_by_task.get(pid, 0.0)
                if prev_nudge > 0 and (ts - prev_nudge) < self.cooldown_sec:
                    continue
                strike = self._s2e_strikes.get(pid, 0) + 1
                self._s2e_strikes[pid] = strike
                self._last_s2e_nudge_by_task[pid] = ts

            silent_min = int((ts - last_ts) // 60)
            lead_worker = next(
                (
                    w
                    for w in active_workers
                    if w.get("persistent")
                    and (
                        w.get("lane") == task.get("lane")
                        or (w.get("room") == room and ("lead" in w.get("lane", "").lower() or "LEAD" in str(w.get("prefix") or "").upper()))
                    )
                ),
                None,
            )
            if strike >= 2 and lead_worker is not None:
                w_status, w_detail = request_lead_handoff(
                    self.board,
                    lead_worker,
                    reason=f"S2E stalled {silent_min}m (strike {strike})",
                    parent_task=task,
                )
                action = "lead_handoff"
            else:
                w_status, w_detail = send_s2e_stall_nudge(self.board, task, silent_min=silent_min, strike=strike)
                action = "s2e_nudge"
            s2e_nudges.append({"task_id": pid, "room": room, "strike": strike, "action": action, "status": w_status, "detail": w_detail})
            with self._lock:
                self._s2e_nudges_sent += 1

        # 3) Lead 24h max lifetime (TTL) mandatory handoff & rotation trigger
        lead_handoffs: list[dict[str, Any]] = []
        for w in active_workers:
            if not w.get("persistent"):
                continue
            lane_l = str(w.get("lane") or "").lower()
            prefix_u = str(w.get("prefix") or "").upper()
            if "lead" not in lane_l and "LEAD" not in prefix_u:
                continue
            created_at = float(w.get("created_at") or 0.0)
            if created_at <= 0 or (ts - created_at) < self.lead_ttl_sec:
                continue
            wid = w["worker_id"]
            with self._lock:
                prev_h = self._last_handoff_by_worker.get(wid, 0.0)
                if prev_h > 0 and (ts - prev_h) < self.lead_handoff_cooldown_sec:
                    continue
                self._last_handoff_by_worker[wid] = ts
            w_status, w_detail = request_lead_handoff(self.board, w, reason="Lead 24h TTL reached")
            lead_handoffs.append({"worker_id": wid, "lane": w["lane"], "room": w.get("room") or "", "status": w_status, "detail": w_detail})
            with self._lock:
                self._lead_handoffs_sent += 1

        with self._lock:
            self._last_tick_at = ts
            self._last_reclaimed = reclaimed

        return {
            "checked_rooms": len(rooms),
            "reclaimed_expired": reclaimed,
            "alerts": alerts,
            "s2e_nudges": s2e_nudges,
            "lead_handoffs": lead_handoffs,
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enabled": self.enabled,
                "running": bool(self._thread and self._thread.is_alive()),
                "interval_sec": self.interval_sec,
                "stall_timeout_sec": self.stall_timeout_sec,
                "s2e_stall_timeout_sec": self.s2e_stall_timeout_sec,
                "lead_ttl_sec": self.lead_ttl_sec,
                "cooldown_sec": self.cooldown_sec,
                "last_tick_at": self._last_tick_at,
                "alerts_sent": self._alerts_sent,
                "s2e_nudges_sent": self._s2e_nudges_sent,
                "lead_handoffs_sent": self._lead_handoffs_sent,
                "last_reclaimed": self._last_reclaimed,
            }
