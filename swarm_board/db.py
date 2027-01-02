"""SQLite-backed atomic task board, worker registry, room messages, and wake circuit-breaker."""

from __future__ import annotations

import os
import re
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

VALID_STATUSES = {"todo", "claimed", "blocked", "review", "done", "failed", "cancelled"}
TERMINAL_OR_STOP_STATUSES = {"done", "review", "blocked", "failed", "cancelled"}
TERMINAL_STATUSES = {"done", "failed", "cancelled"}
VALID_WORKER_STATUSES = {"spawning", "active", "retiring", "stopped"}
WORKER_AGING_THRESHOLD = 15
PROJECT_ROOT = Path(__file__).resolve().parent.parent


def default_db_path() -> Path:
    env_path = os.environ.get("SWARM_BOARD_DB", "").strip()
    if env_path:
        return Path(env_path).expanduser().resolve()
    return PROJECT_ROOT / "data" / "board.sqlite3"


def _safe_rollback(conn: sqlite3.Connection) -> None:
    if conn.in_transaction:
        conn.execute("ROLLBACK")


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_session_url(url: str | None) -> str:
    s = str(url or "").strip()
    if not s:
        return ""
    return re.sub(r"(https?://gemini\.google\.com/app/)c_([0-9a-fA-F]+)", r"\1\2", s)


def _row_to_task(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["archived"] = bool(d.get("archived", 0))
    d["s2e_mode"] = bool(d.get("s2e_mode", 0))
    d["created_at_iso"] = _iso(d.get("created_at"))
    d["updated_at_iso"] = _iso(d.get("updated_at"))
    d["lease_until_iso"] = _iso(d.get("lease_until"))
    return d


def _row_to_worker(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["persistent"] = bool(d.get("persistent"))
    d["tasks_completed"] = int(d.get("tasks_completed") or 0)
    d["session_url"] = _normalize_session_url(d.get("session_url"))
    d["aging"] = bool(d["persistent"] and d["status"] == "active" and d["tasks_completed"] >= WORKER_AGING_THRESHOLD)
    d["created_at_iso"] = _iso(d.get("created_at"))
    d["updated_at_iso"] = _iso(d.get("updated_at"))
    d["last_seen_at_iso"] = _iso(d.get("last_seen_at"))
    d["retired_at_iso"] = _iso(d.get("retired_at"))
    return d


def _row_to_message(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["created_at_iso"] = _iso(d.get("created_at"))
    return d


class SwarmBoard:
    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = Path(db_path).expanduser().resolve() if db_path else default_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=15000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    task_id TEXT PRIMARY KEY,
                    lane TEXT NOT NULL,
                    title TEXT NOT NULL,
                    goal TEXT NOT NULL,
                    payload TEXT NOT NULL DEFAULT '',
                    input_ref TEXT NOT NULL DEFAULT '',
                    output_ref TEXT NOT NULL DEFAULT '',
                    result_summary TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'todo',
                    priority INTEGER NOT NULL DEFAULT 0,
                    created_by TEXT NOT NULL DEFAULT 'agy',
                    owner TEXT,
                    lease_until REAL,
                    attempt INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL DEFAULT 3,
                    wake_status TEXT NOT NULL DEFAULT 'none',
                    wake_detail TEXT NOT NULL DEFAULT '',
                    project TEXT NOT NULL DEFAULT '',
                    room TEXT NOT NULL DEFAULT '',
                    wake_mode TEXT NOT NULL DEFAULT 'monitor',
                    hop_count INTEGER NOT NULL DEFAULT 0,
                    max_hops INTEGER NOT NULL DEFAULT 3,
                    parent_task_id TEXT,
                    target_bridge TEXT NOT NULL DEFAULT '',
                    archived INTEGER NOT NULL DEFAULT 0,
                    s2e_mode INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_tasks_lane_status
                    ON tasks (lane, status, priority DESC, created_at ASC);
                CREATE INDEX IF NOT EXISTS idx_tasks_lease
                    ON tasks (status, lease_until);

                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    actor TEXT NOT NULL DEFAULT '',
                    detail TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    FOREIGN KEY (task_id) REFERENCES tasks(task_id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_events_task
                    ON events (task_id, id ASC);

                CREATE TABLE IF NOT EXISTS workers (
                    worker_id TEXT PRIMARY KEY,
                    lane TEXT NOT NULL,
                    project TEXT NOT NULL DEFAULT '',
                    room TEXT NOT NULL DEFAULT '',
                    prefix TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'cloud',
                    persistent INTEGER NOT NULL DEFAULT 1,
                    status TEXT NOT NULL DEFAULT 'spawning',
                    prompt_summary TEXT NOT NULL DEFAULT '',
                    target_bridge TEXT NOT NULL DEFAULT '',
                    session_url TEXT NOT NULL DEFAULT '',
                    tasks_completed INTEGER NOT NULL DEFAULT 0,
                    last_seen_at REAL,
                    retired_at REAL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_workers_lane
                    ON workers (lane, status);

                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    room TEXT NOT NULL,
                    sender TEXT NOT NULL,
                    target_lane TEXT NOT NULL DEFAULT '',
                    body TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_messages_room
                    ON messages (room, id ASC);

                CREATE TABLE IF NOT EXISTS wake_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL DEFAULT '',
                    room TEXT NOT NULL DEFAULT '',
                    mode TEXT NOT NULL,
                    recipient TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_wake_log_time
                    ON wake_log (created_at DESC);

                CREATE TABLE IF NOT EXISTS quota_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    five_hour_pct REAL,
                    five_hour_reset TEXT NOT NULL DEFAULT '',
                    weekly_pct REAL,
                    weekly_reset TEXT NOT NULL DEFAULT '',
                    plan TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL DEFAULT 'manual',
                    note TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL
                );
                """
            )
            # Safe forward migration for existing v0.1 databases
            existing_cols = {r["name"] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
            migrations = [
                ("project", "TEXT NOT NULL DEFAULT ''"),
                ("room", "TEXT NOT NULL DEFAULT ''"),
                ("wake_mode", "TEXT NOT NULL DEFAULT 'monitor'"),
                ("hop_count", "INTEGER NOT NULL DEFAULT 0"),
                ("max_hops", "INTEGER NOT NULL DEFAULT 3"),
                ("parent_task_id", "TEXT"),
                ("target_bridge", "TEXT NOT NULL DEFAULT ''"),
                ("archived", "INTEGER NOT NULL DEFAULT 0"),
                ("s2e_mode", "INTEGER NOT NULL DEFAULT 0"),
            ]
            for col_name, col_def in migrations:
                if col_name not in existing_cols:
                    conn.execute(f"ALTER TABLE tasks ADD COLUMN {col_name} {col_def}")
            worker_cols = {r["name"] for r in conn.execute("PRAGMA table_info(workers)").fetchall()}
            worker_migrations = [
                ("target_bridge", "TEXT NOT NULL DEFAULT ''"),
                ("session_url", "TEXT NOT NULL DEFAULT ''"),
                ("tasks_completed", "INTEGER NOT NULL DEFAULT 0"),
                ("last_seen_at", "REAL"),
                ("retired_at", "REAL"),
            ]
            for col_name, col_def in worker_migrations:
                if col_name not in worker_cols:
                    conn.execute(f"ALTER TABLE workers ADD COLUMN {col_name} {col_def}")
        finally:
            conn.close()

    def _add_event(
        self,
        conn: sqlite3.Connection,
        task_id: str,
        event_type: str,
        actor: str,
        detail: str,
        now: float,
    ) -> None:
        conn.execute(
            "INSERT INTO events (task_id, event_type, actor, detail, created_at) VALUES (?, ?, ?, ?, ?)",
            (task_id, event_type, actor, detail, now),
        )

    def _reclaim_expired_in_tx(self, conn: sqlite3.Connection, now: float) -> int:
        expired = conn.execute(
            "SELECT task_id, owner, attempt, max_attempts FROM tasks "
            "WHERE status = 'claimed' AND lease_until IS NOT NULL AND lease_until < ?",
            (now,),
        ).fetchall()
        for row in expired:
            next_status = "todo" if row["attempt"] < row["max_attempts"] else "failed"
            detail = (
                f"Lease expired for owner={row['owner']}; "
                f"transitioned to {next_status} (attempt {row['attempt']}/{row['max_attempts']})"
            )
            conn.execute(
                "UPDATE tasks SET status = ?, owner = NULL, lease_until = NULL, updated_at = ? WHERE task_id = ?",
                (next_status, now, row["task_id"]),
            )
            self._add_event(conn, row["task_id"], "reclaimed", "system", detail, now)
        return len(expired)

    # ---------- Wake rate-limit ledger ----------

    def count_recent_wakes(self, window_seconds: int = 3600) -> int:
        cutoff = time.time() - max(1, int(window_seconds))
        conn = self._connect()
        try:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM wake_log WHERE created_at >= ?", (cutoff,)).fetchone()
            return int(row["cnt"]) if row else 0
        finally:
            conn.close()

    def log_wake(self, *, mode: str, recipient: str, subject: str, task_id: str = "", room: str = "") -> None:
        now = time.time()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "INSERT INTO wake_log (task_id, room, mode, recipient, subject, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (task_id, room, mode, recipient, subject, now),
            )
            conn.execute("COMMIT")
        except Exception:
            _safe_rollback(conn)
            raise
        finally:
            conn.close()

    # ---------- Tasks ----------

    def create_task(
        self,
        *,
        lane: str,
        title: str,
        goal: str,
        payload: str = "",
        input_ref: str = "",
        priority: int = 0,
        created_by: str = "agy",
        max_attempts: int = 3,
        task_id: str | None = None,
        project: str = "",
        room: str = "",
        wake_mode: str = "monitor",
        hop_count: int = 0,
        max_hops: int = 3,
        parent_task_id: str | None = None,
        target_bridge: str = "",
        s2e_mode: bool = False,
    ) -> dict[str, Any]:
        lane_clean = lane.strip().lower()
        if not lane_clean:
            raise ValueError("lane must be non-empty")
        if not title.strip():
            raise ValueError("title must be non-empty")
        if not goal.strip():
            raise ValueError("goal must be non-empty")

        tid = task_id.strip() if task_id else f"t-{uuid.uuid4().hex[:8]}"
        room_clean = room.strip() or project.strip() or tid
        now = time.time()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            parent_clean = parent_task_id.strip() if parent_task_id else None
            resolved_hop = max(0, int(hop_count))
            if parent_clean:
                parent_row = conn.execute(
                    "SELECT hop_count FROM tasks WHERE task_id = ?", (parent_clean,)
                ).fetchone()
                if parent_row is not None:
                    resolved_hop = max(resolved_hop, int(parent_row["hop_count"]) + 1)
                else:
                    resolved_hop = max(1, resolved_hop)
            conn.execute(
                """
                INSERT INTO tasks (
                    task_id, lane, title, goal, payload, input_ref,
                    status, priority, created_by, max_attempts,
                    project, room, wake_mode, hop_count, max_hops, parent_task_id, target_bridge, s2e_mode,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'todo', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tid,
                    lane_clean,
                    title.strip(),
                    goal.strip(),
                    payload,
                    input_ref.strip(),
                    int(priority),
                    created_by.strip() or "agy",
                    max(1, int(max_attempts)),
                    project.strip(),
                    room_clean,
                    wake_mode.strip().lower() or "monitor",
                    resolved_hop,
                    max(1, int(max_hops)),
                    parent_clean,
                    target_bridge.strip(),
                    int(bool(s2e_mode)),
                    now,
                    now,
                ),
            )
            self._add_event(
                conn,
                tid,
                "created",
                created_by,
                f"lane={lane_clean} mode={wake_mode} hop={resolved_hop}/{max_hops} title={title.strip()}",
                now,
            )
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (tid,)).fetchone()
            conn.execute("COMMIT")
            return _row_to_task(row)
        except Exception:
            _safe_rollback(conn)
            raise
        finally:
            conn.close()

    def set_s2e_mode(self, task_id: str, enabled: bool, *, actor: str = "cli") -> dict[str, Any]:
        """Toggle Swarm2End (s2e) goal mode on an existing task card in place."""
        now = time.time()
        val = 1 if enabled else 0
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if row is None:
                raise KeyError(f"Task not found: {task_id}")
            conn.execute(
                "UPDATE tasks SET s2e_mode = ?, updated_at = ? WHERE task_id = ?",
                (val, now, task_id),
            )
            self._add_event(
                conn,
                task_id,
                "s2e_mode_updated",
                actor.strip() or "cli",
                f"s2e_mode={'on' if enabled else 'off'}",
                now,
            )
            updated = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            conn.execute("COMMIT")
            return _row_to_task(updated)
        except Exception:
            _safe_rollback(conn)
            raise
        finally:
            conn.close()

    def record_wake_result(self, task_id: str, wake_status: str, wake_detail: str = "") -> dict[str, Any]:
        now = time.time()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE tasks SET wake_status = ?, wake_detail = ?, updated_at = ? WHERE task_id = ?",
                (wake_status, wake_detail, now, task_id),
            )
            self._add_event(conn, task_id, f"wake_{wake_status}", "wake", wake_detail, now)
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            conn.execute("COMMIT")
            if row is None:
                raise KeyError(f"Task not found: {task_id}")
            return _row_to_task(row)
        except Exception:
            _safe_rollback(conn)
            raise
        finally:
            conn.close()

    def claim_task(
        self,
        *,
        lane: str | None = None,
        owner: str,
        lease_seconds: int = 600,
        task_id: str | None = None,
    ) -> dict[str, Any] | None:
        owner_clean = owner.strip()
        if not owner_clean:
            raise ValueError("owner must be non-empty")
        lease_sec = max(1, int(lease_seconds))
        now = time.time()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._reclaim_expired_in_tx(conn, now)

            if task_id:
                row = conn.execute(
                    "SELECT * FROM tasks WHERE task_id = ? AND status = 'todo'",
                    (task_id.strip(),),
                ).fetchone()
            elif lane:
                row = conn.execute(
                    "SELECT * FROM tasks WHERE lane = ? AND status = 'todo' "
                    "ORDER BY priority DESC, created_at ASC LIMIT 1",
                    (lane.strip().lower(),),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM tasks WHERE status = 'todo' "
                    "ORDER BY priority DESC, created_at ASC LIMIT 1"
                ).fetchone()

            if row is None:
                conn.execute("COMMIT")
                return None

            lease_until = now + lease_sec
            new_attempt = int(row["attempt"]) + 1
            conn.execute(
                """
                UPDATE tasks
                SET status = 'claimed', owner = ?, lease_until = ?, attempt = ?, updated_at = ?
                WHERE task_id = ? AND status = 'todo'
                """,
                (owner_clean, lease_until, new_attempt, now, row["task_id"]),
            )
            self._add_event(
                conn,
                row["task_id"],
                "claimed",
                owner_clean,
                f"attempt={new_attempt} lease_seconds={lease_sec}",
                now,
            )
            conn.execute(
                "UPDATE workers SET last_seen_at = ?, updated_at = ? WHERE worker_id = ?",
                (now, now, owner_clean),
            )
            updated = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (row["task_id"],)).fetchone()
            conn.execute("COMMIT")
            return _row_to_task(updated)
        except Exception:
            _safe_rollback(conn)
            raise
        finally:
            conn.close()

    def heartbeat_task(
        self,
        *,
        task_id: str,
        owner: str,
        lease_seconds: int = 600,
        note: str = "",
    ) -> dict[str, Any]:
        now = time.time()
        lease_sec = max(1, int(lease_seconds))
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if row is None:
                raise KeyError(f"Task not found: {task_id}")
            if row["status"] != "claimed":
                raise ValueError(f"Task {task_id} is not claimed (status={row['status']})")
            if row["owner"] != owner:
                raise PermissionError(f"Task {task_id} is owned by {row['owner']}, not {owner}")

            new_lease = now + lease_sec
            conn.execute(
                "UPDATE tasks SET lease_until = ?, updated_at = ? WHERE task_id = ?",
                (new_lease, now, task_id),
            )
            self._add_event(conn, task_id, "heartbeat", owner, note or f"extended {lease_sec}s", now)
            conn.execute(
                "UPDATE workers SET last_seen_at = ?, updated_at = ? WHERE worker_id = ?",
                (now, now, owner),
            )
            updated = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            conn.execute("COMMIT")
            return _row_to_task(updated)
        except Exception:
            _safe_rollback(conn)
            raise
        finally:
            conn.close()

    def update_task(
        self,
        *,
        task_id: str,
        status: str,
        owner: str | None = None,
        output_ref: str | None = None,
        result_summary: str | None = None,
        note: str = "",
        force: bool = False,
    ) -> dict[str, Any]:
        st = status.strip().lower()
        if st not in VALID_STATUSES:
            raise ValueError(f"Invalid status {status!r}; expected one of {sorted(VALID_STATUSES)}")
        now = time.time()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if row is None:
                raise KeyError(f"Task not found: {task_id}")
            prev_status = str(row["status"] or "")
            if owner and row["owner"] and prev_status == "claimed" and row["owner"] != owner:
                raise PermissionError(f"Task {task_id} is owned by {row['owner']}, not {owner}")
            if not force and prev_status in TERMINAL_STATUSES and st != prev_status:
                raise ValueError(
                    f"Task {task_id} is already in terminal status '{prev_status}'; cannot transition to '{st}'"
                )

            new_output = row["output_ref"] if output_ref is None else output_ref
            new_summary = row["result_summary"] if result_summary is None else result_summary
            new_lease = None if st in TERMINAL_STATUSES or st in {"todo", "blocked", "review"} else row["lease_until"]
            new_owner = None if st == "todo" else (owner or row["owner"])

            conn.execute(
                """
                UPDATE tasks
                SET status = ?, owner = ?, lease_until = ?, output_ref = ?, result_summary = ?, updated_at = ?
                WHERE task_id = ?
                """,
                (st, new_owner, new_lease, new_output, new_summary, now, task_id),
            )
            detail = note or (result_summary[:200] if result_summary else f"status->{st}")
            self._add_event(conn, task_id, st, owner or "system", detail, now)
            effective_owner = (owner or row["owner"] or "").strip()
            if effective_owner and st in TERMINAL_STATUSES:
                w_row = conn.execute(
                    "SELECT worker_id, persistent, status FROM workers WHERE worker_id = ?",
                    (effective_owner,),
                ).fetchone()
                if w_row is not None:
                    inc = 1 if (st == "done" and prev_status != "done") else 0
                    if not bool(w_row["persistent"]) and w_row["status"] != "stopped":
                        conn.execute(
                            "UPDATE workers SET tasks_completed = tasks_completed + ?, "
                            "last_seen_at = ?, status = 'stopped', retired_at = ?, updated_at = ? "
                            "WHERE worker_id = ?",
                            (inc, now, now, now, effective_owner),
                        )
                    else:
                        conn.execute(
                            "UPDATE workers SET tasks_completed = tasks_completed + ?, "
                            "last_seen_at = ?, updated_at = ? WHERE worker_id = ?",
                            (inc, now, now, effective_owner),
                        )
            updated = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            conn.execute("COMMIT")
            return _row_to_task(updated)
        except Exception:
            _safe_rollback(conn)
            raise
        finally:
            conn.close()

    def get_task(self, task_id: str, *, include_events: bool = True) -> dict[str, Any]:
        now = time.time()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._reclaim_expired_in_tx(conn, now)
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if row is None:
                raise KeyError(f"Task not found: {task_id}")
            task = _row_to_task(row)
            if include_events:
                ev_rows = conn.execute(
                    "SELECT id, event_type, actor, detail, created_at FROM events "
                    "WHERE task_id = ? ORDER BY id ASC",
                    (task_id,),
                ).fetchall()
                task["events"] = [
                    {
                        "id": e["id"],
                        "event_type": e["event_type"],
                        "actor": e["actor"],
                        "detail": e["detail"],
                        "created_at_iso": _iso(e["created_at"]),
                    }
                    for e in ev_rows
                ]
            conn.execute("COMMIT")
            return task
        except Exception:
            _safe_rollback(conn)
            raise
        finally:
            conn.close()

    def list_child_tasks(self, parent_task_id: str) -> list[dict[str, Any]]:
        """Return non-archived child tasks sharing parent_task_id, ordered by created_at."""
        pid = (parent_task_id or "").strip()
        if not pid:
            return []
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM tasks WHERE parent_task_id = ? AND archived = 0 ORDER BY created_at ASC",
                (pid,),
            ).fetchall()
            return [_row_to_task(r) for r in rows]
        finally:
            conn.close()

    def record_parent_callback_event(
        self,
        parent_task_id: str,
        *,
        status: str,
        detail: str,
        actor: str = "callback",
    ) -> None:
        now = time.time()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._add_event(conn, parent_task_id, f"callback_{status}", actor, detail, now)
            conn.execute("COMMIT")
        except Exception:
            _safe_rollback(conn)
            raise
        finally:
            conn.close()

    def claim_callback_event(
        self,
        parent_task_id: str,
        *,
        event_type: str,
        detail: str,
        actor: str = "callback",
    ) -> bool:
        """Atomically claim a callback event in SQLite; returns False if already claimed."""
        now = time.time()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            existing = conn.execute(
                "SELECT id FROM events WHERE task_id = ? AND event_type = ? AND detail = ? LIMIT 1",
                (parent_task_id, event_type, detail),
            ).fetchone()
            if existing is not None:
                conn.execute("COMMIT")
                return False
            self._add_event(conn, parent_task_id, event_type, actor, detail, now)
            conn.execute("COMMIT")
            return True
        except Exception:
            _safe_rollback(conn)
            raise
        finally:
            conn.close()

    def wait_task(
        self,
        task_id: str,
        *,
        timeout_seconds: float = 120.0,
        poll_interval: float = 2.0,
    ) -> dict[str, Any]:
        deadline = time.time() + max(0.5, min(300.0, float(timeout_seconds)))
        interval = max(0.1, min(10.0, float(poll_interval)))
        while True:
            task = self.get_task(task_id, include_events=True)
            if task["status"] in TERMINAL_OR_STOP_STATUSES:
                return {"timed_out": False, "task": task}
            remaining = deadline - time.time()
            if remaining <= 0:
                return {"timed_out": True, "task": task}
            time.sleep(min(interval, remaining))

    def cancel_task(self, task_id: str, *, actor: str = "agy", reason: str = "") -> dict[str, Any]:
        return self.update_task(
            task_id=task_id,
            status="cancelled",
            owner=None,
            note=reason.strip() or f"cancelled by {actor}",
        )

    def archive_tasks(
        self,
        *,
        task_id: str | None = None,
        lane: str | None = None,
        project: str | None = None,
        older_than_hours: float | None = None,
    ) -> dict[str, Any]:
        now = time.time()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            clauses = ["archived = 0", "status IN ('done', 'failed', 'cancelled')"]
            params: list[Any] = []
            if task_id:
                clauses.append("task_id = ?")
                params.append(task_id.strip())
            if lane:
                clauses.append("lane = ?")
                params.append(lane.strip().lower())
            if project:
                clauses.append("project = ?")
                params.append(project.strip())
            if older_than_hours is not None:
                cutoff = now - max(0.0, float(older_than_hours)) * 3600.0
                clauses.append("updated_at <= ?")
                params.append(cutoff)
            where = " AND ".join(clauses)
            rows = conn.execute(f"SELECT task_id FROM tasks WHERE {where}", params).fetchall()
            archived_ids = [r["task_id"] for r in rows]
            for tid in archived_ids:
                conn.execute("UPDATE tasks SET archived = 1, updated_at = ? WHERE task_id = ?", (now, tid))
                self._add_event(conn, tid, "archived", "system", "archived from active board", now)
            conn.execute("COMMIT")
            return {"archived_count": len(archived_ids), "task_ids": archived_ids}
        except Exception:
            _safe_rollback(conn)
            raise
        finally:
            conn.close()

    def list_board(
        self,
        *,
        lane: str | None = None,
        status: str | None = None,
        project: str | None = None,
        include_archived: bool = False,
        limit: int = 50,
    ) -> dict[str, Any]:
        now = time.time()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            reclaimed = self._reclaim_expired_in_tx(conn, now)
            clauses: list[str] = []
            params: list[Any] = []
            if not include_archived:
                clauses.append("archived = 0")
            if lane:
                clauses.append("lane = ?")
                params.append(lane.strip().lower())
            if status:
                clauses.append("status = ?")
                params.append(status.strip().lower())
            if project:
                clauses.append("project = ?")
                params.append(project.strip())
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            rows = conn.execute(
                f"SELECT * FROM tasks {where} ORDER BY priority DESC, created_at DESC LIMIT ?",
                (*params, max(1, min(1000, int(limit)))),
            ).fetchall()

            counts_where = "" if include_archived else "WHERE archived = 0"
            counts_rows = conn.execute(
                f"SELECT status, COUNT(*) AS cnt FROM tasks {counts_where} GROUP BY status"
            ).fetchall()
            counts = {r["status"]: r["cnt"] for r in counts_rows}
            conn.execute("COMMIT")
            return {
                "reclaimed_expired": reclaimed,
                "include_archived": include_archived,
                "counts": counts,
                "tasks": [_row_to_task(r) for r in rows],
            }
        except Exception:
            _safe_rollback(conn)
            raise
        finally:
            conn.close()

    # ---------- Workers registry ----------

    def register_worker(
        self,
        *,
        lane: str,
        prefix: str,
        project: str = "",
        room: str = "",
        kind: str = "cloud",
        persistent: bool = True,
        prompt_summary: str = "",
        target_bridge: str = "",
        session_url: str = "",
        worker_id: str | None = None,
    ) -> dict[str, Any]:
        lane_clean = lane.strip().lower()
        wid = worker_id.strip() if worker_id else f"w-{lane_clean}-{uuid.uuid4().hex[:6]}"
        now = time.time()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO workers (
                    worker_id, lane, project, room, prefix, kind, persistent, status, prompt_summary, target_bridge, session_url, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'spawning', ?, ?, ?, ?, ?)
                """,
                (
                    wid,
                    lane_clean,
                    project.strip(),
                    room.strip() or project.strip() or lane_clean,
                    prefix.strip(),
                    kind.strip().lower() or "cloud",
                    1 if persistent else 0,
                    prompt_summary.strip()[:400],
                    target_bridge.strip(),
                    _normalize_session_url(session_url),
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM workers WHERE worker_id = ?", (wid,)).fetchone()
            conn.execute("COMMIT")
            return _row_to_worker(row)
        except Exception:
            _safe_rollback(conn)
            raise
        finally:
            conn.close()

    def get_worker(self, worker_id: str) -> dict[str, Any]:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM workers WHERE worker_id = ?", (worker_id.strip(),)).fetchone()
            if row is None:
                raise KeyError(f"Worker not found: {worker_id}")
            return _row_to_worker(row)
        finally:
            conn.close()

    def update_worker_status(
        self,
        worker_id: str,
        status: str,
        *,
        session_url: str | None = None,
    ) -> dict[str, Any]:
        st = status.strip().lower()
        if st not in VALID_WORKER_STATUSES:
            raise ValueError(f"Invalid worker status {status!r}; expected one of {sorted(VALID_WORKER_STATUSES)}")
        now = time.time()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if st == "stopped":
                conn.execute(
                    "UPDATE workers SET status = ?, retired_at = ?, updated_at = ? WHERE worker_id = ?",
                    (st, now, now, worker_id.strip()),
                )
            elif st == "active":
                conn.execute(
                    "UPDATE workers SET status = ?, last_seen_at = ?, updated_at = ? WHERE worker_id = ?",
                    (st, now, now, worker_id.strip()),
                )
            else:
                conn.execute(
                    "UPDATE workers SET status = ?, updated_at = ? WHERE worker_id = ?",
                    (st, now, worker_id.strip()),
                )
            if session_url is not None:
                conn.execute(
                    "UPDATE workers SET session_url = ?, updated_at = ? WHERE worker_id = ?",
                    (_normalize_session_url(session_url), now, worker_id.strip()),
                )
            row = conn.execute("SELECT * FROM workers WHERE worker_id = ?", (worker_id.strip(),)).fetchone()
            conn.execute("COMMIT")
            if row is None:
                raise KeyError(f"Worker not found: {worker_id}")
            return _row_to_worker(row)
        except Exception:
            _safe_rollback(conn)
            raise
        finally:
            conn.close()

    def list_workers(
        self,
        *,
        lane: str | None = None,
        status: str | None = None,
        room: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if lane:
            clauses.append("lane = ?")
            params.append(lane.strip().lower())
        if status:
            clauses.append("status = ?")
            params.append(status.strip().lower())
        if room:
            clauses.append("room = ?")
            params.append(room.strip())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        conn = self._connect()
        try:
            rows = conn.execute(
                f"SELECT * FROM workers {where} ORDER BY created_at DESC LIMIT 100",
                params,
            ).fetchall()
            return [_row_to_worker(r) for r in rows]
        finally:
            conn.close()

    # ---------- Shared room messages ----------

    def post_message(
        self,
        *,
        room: str,
        sender: str,
        body: str,
        target_lane: str = "",
    ) -> dict[str, Any]:
        room_clean = room.strip()
        sender_clean = sender.strip()
        lane_clean = target_lane.strip().lower()
        if not room_clean:
            raise ValueError("room must be non-empty")
        if not sender_clean:
            raise ValueError("sender must be non-empty")
        if not body.strip():
            raise ValueError("body must be non-empty")
        # Hard isolation: block direct chat from Lead/Workers to the one-shot S2E reviewer
        is_system = sender_clean.lower() in {"system", "s2e-gate"}
        if not is_system and (
            lane_clean in {"s2e-review", "reviewer", "s2e-reviewer"}
            or room_clean.lower().endswith(":s2e-review")
        ):
            raise PermissionError(
                "Direct messaging to the S2E reviewer is forbidden; reviewer is isolated and one-shot."
            )
        now = time.time()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                "INSERT INTO messages (room, sender, target_lane, body, created_at) VALUES (?, ?, ?, ?, ?)",
                (room_clean, sender_clean, lane_clean, body.strip(), now),
            )
            row = conn.execute("SELECT * FROM messages WHERE id = ?", (cur.lastrowid,)).fetchone()
            conn.execute("COMMIT")
            return _row_to_message(row)
        except Exception:
            _safe_rollback(conn)
            raise
        finally:
            conn.close()

    def read_messages(
        self,
        *,
        room: str,
        after_id: int = 0,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM messages WHERE room = ? AND id > ? ORDER BY id ASC LIMIT ?",
                (room.strip(), int(after_id), max(1, min(200, int(limit)))),
            ).fetchall()
            return [_row_to_message(r) for r in rows]
        finally:
            conn.close()

    def list_recent_messages(
        self,
        *,
        room: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            lim = max(1, min(500, int(limit)))
            if room and room.strip():
                rows = conn.execute(
                    "SELECT * FROM (SELECT * FROM messages WHERE room = ? ORDER BY id DESC LIMIT ?) ORDER BY id ASC",
                    (room.strip(), lim),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM (SELECT * FROM messages ORDER BY id DESC LIMIT ?) ORDER BY id ASC",
                    (lim,),
                ).fetchall()
            return [_row_to_message(r) for r in rows]
        finally:
            conn.close()

    # ---------- Quota ledger & account snapshots ----------

    def set_quota_snapshot(
        self,
        *,
        five_hour_pct: float | None = None,
        five_hour_reset: str = "",
        weekly_pct: float | None = None,
        weekly_reset: str = "",
        plan: str = "",
        source: str = "manual",
        note: str = "",
    ) -> dict[str, Any]:
        now = time.time()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.execute(
                """
                INSERT INTO quota_snapshots (
                    five_hour_pct, five_hour_reset, weekly_pct, weekly_reset, plan, source, note, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    float(five_hour_pct) if five_hour_pct is not None else None,
                    str(five_hour_reset or "").strip(),
                    float(weekly_pct) if weekly_pct is not None else None,
                    str(weekly_reset or "").strip(),
                    str(plan or "").strip(),
                    str(source or "manual").strip(),
                    str(note or "").strip(),
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM quota_snapshots WHERE id = ?", (cur.lastrowid,)).fetchone()
            conn.execute("COMMIT")
            d = dict(row)
            d["updated_at_iso"] = _iso(d.get("updated_at"))
            return d
        except Exception:
            _safe_rollback(conn)
            raise
        finally:
            conn.close()

    def get_quota_status(
        self,
        *,
        hourly_limit: int = 20,
        max_active_schedules: int = 50,
    ) -> dict[str, Any]:
        now = time.time()
        conn = self._connect()
        try:
            def _wake_cnt(window_sec: int, mode_filter: str | None = None) -> int:
                cutoff = now - window_sec
                if mode_filter:
                    row = conn.execute(
                        "SELECT COUNT(*) AS cnt FROM wake_log WHERE created_at >= ? AND mode = ?",
                        (cutoff, mode_filter),
                    ).fetchone()
                else:
                    row = conn.execute(
                        "SELECT COUNT(*) AS cnt FROM wake_log WHERE created_at >= ?",
                        (cutoff,),
                    ).fetchone()
                return int(row["cnt"]) if row else 0

            wakes_1h = _wake_cnt(3600)
            wakes_5h = _wake_cnt(5 * 3600)
            spawns_5h = _wake_cnt(5 * 3600, "spawn")
            wakes_7d = _wake_cnt(7 * 86400)
            spawns_7d = _wake_cnt(7 * 86400, "spawn")

            w_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM workers WHERE persistent = 1 AND status IN ('active', 'retiring')"
            ).fetchone()
            active_workers = int(w_row["cnt"]) if w_row else 0

            c_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM tasks WHERE status = 'claimed'"
            ).fetchone()
            running_tasks = int(c_row["cnt"]) if c_row else 0

            snap_row = conn.execute(
                "SELECT * FROM quota_snapshots ORDER BY id DESC LIMIT 1"
            ).fetchone()
        finally:
            conn.close()

        snapshot: dict[str, Any] | None = None
        if snap_row is not None:
            snapshot = dict(snap_row)
            age = max(0.0, now - float(snapshot["updated_at"]))
            snapshot["updated_at_iso"] = _iso(snapshot.get("updated_at"))
            snapshot["age_seconds"] = round(age, 1)
            snapshot["stale"] = age > 1800.0

        advisory = "ok"
        if wakes_1h >= hourly_limit:
            advisory = "hourly_limit_reached"
        elif snapshot and snapshot.get("five_hour_pct") is not None and snapshot["five_hour_pct"] >= 85.0:
            advisory = "caution_5h_high"
        elif snapshot and snapshot.get("weekly_pct") is not None and snapshot["weekly_pct"] >= 85.0:
            advisory = "caution_weekly_high"

        return {
            "advisory": advisory,
            "local_usage": {
                "wakes_last_1h": wakes_1h,
                "hourly_limit": hourly_limit,
                "hourly_remaining": max(0, hourly_limit - wakes_1h),
                "wakes_last_5h": wakes_5h,
                "spawns_last_5h": spawns_5h,
                "wakes_last_7d": wakes_7d,
                "spawns_last_7d": spawns_7d,
                "active_persistent_workers": active_workers,
                "max_active_schedules": max_active_schedules,
                "running_claimed_tasks": running_tasks,
            },
            "account_snapshot": snapshot,
        }
