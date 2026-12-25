from __future__ import annotations

import csv
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo


SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS employees (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    email TEXT NOT NULL UNIQUE COLLATE NOCASE,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_email TEXT NOT NULL COLLATE NOCASE,
    title TEXT NOT NULL,
    deadline TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending', -- pending, in_progress, blocked, done
    task_type TEXT NOT NULL DEFAULT 'short_term', -- short_term, long_term
    last_reminded_at TEXT,
    last_followup_at TEXT,
    completed_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    google_event_id TEXT UNIQUE,
    title TEXT NOT NULL,
    start_time TEXT NOT NULL,
    end_time TEXT NOT NULL,
    attendees_json TEXT NOT NULL DEFAULT '[]',
    meet_link TEXT DEFAULT '',
    meet_space_name TEXT DEFAULT '',
    access_type TEXT DEFAULT 'OPEN',
    organizer_email TEXT NOT NULL COLLATE NOCASE,
    status TEXT NOT NULL DEFAULT 'scheduled', -- scheduled, cancelled
    reminder_sent_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS email_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    direction TEXT NOT NULL, -- sent, received
    message_id TEXT,
    thread_id TEXT,
    in_reply_to TEXT,
    sender TEXT NOT NULL,
    recipient TEXT NOT NULL,
    original_recipient TEXT,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    status TEXT NOT NULL, -- sent, dry_run, received, failed, skipped
    idempotency_key TEXT UNIQUE,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_email_logs_message_id ON email_logs(message_id);
CREATE INDEX IF NOT EXISTS idx_email_logs_thread_id ON email_logs(thread_id);
CREATE INDEX IF NOT EXISTS idx_email_logs_created_at ON email_logs(created_at);

CREATE TABLE IF NOT EXISTS thread_reply_counts (
    thread_id TEXT NOT NULL,
    reply_date TEXT NOT NULL, -- YYYY-MM-DD in Asia/Kolkata
    count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (thread_id, reply_date)
);

CREATE TABLE IF NOT EXISTS hr_approvals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    approval_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending', -- pending, approved, rejected
    message_id TEXT,
    requested_at TEXT NOT NULL,
    resolved_at TEXT
);

CREATE TABLE IF NOT EXISTS long_term_memory (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    employee_email TEXT NOT NULL COLLATE NOCASE,
    event_type TEXT NOT NULL,
    summary TEXT NOT NULL,
    details_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ltm_employee ON long_term_memory(employee_email);

CREATE TABLE IF NOT EXISTS app_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    scope TEXT NOT NULL, -- user, global
    owner_email TEXT COLLATE NOCASE,
    rule_text TEXT NOT NULL,
    created_by TEXT NOT NULL COLLATE NOCASE,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scheduled_emails (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recipient TEXT NOT NULL COLLATE NOCASE,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    send_at TEXT NOT NULL,
    created_by TEXT NOT NULL COLLATE NOCASE,
    status TEXT NOT NULL DEFAULT 'pending', -- pending, sent, cancelled, failed
    sent_at TEXT,
    created_at TEXT NOT NULL
);
"""


class Database:
    """SQLite persistence layer for employees, tasks, events, email logs, and memory."""

    def __init__(self, db_path: str | Path, tz_name: str = "Asia/Kolkata") -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.tz = ZoneInfo(tz_name)
        self.init_schema()

    def _now_iso(self) -> str:
        return datetime.now(self.tz).isoformat()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(SCHEMA_SQL)

    # --- Employees ---
    def upsert_employee(self, name: str, email: str, active: bool = True) -> int:
        now = self._now_iso()
        email_norm = email.strip().lower()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO employees (name, email, active, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(email) DO UPDATE SET
                    name = excluded.name,
                    active = excluded.active,
                    updated_at = excluded.updated_at
                """,
                (name.strip(), email_norm, 1 if active else 0, now, now),
            )
            row = conn.execute("SELECT id FROM employees WHERE email = ?", (email_norm,)).fetchone()
            return int(row["id"])

    def import_employees_csv(self, csv_path: str | Path) -> int:
        count = 0
        with open(csv_path, "r", encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                name = (row.get("name") or "").strip()
                email = (row.get("email") or "").strip().lower()
                active_raw = (row.get("active") or "true").strip().lower()
                active = active_raw in {"1", "true", "yes", "active", "y"}
                if name and email:
                    self.upsert_employee(name, email, active)
                    count += 1
        return count

    def get_employee(self, email: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM employees WHERE email = ?", (email.strip().lower(),)
            ).fetchone()
            return dict(row) if row else None

    def list_active_employees(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM employees WHERE active = 1 ORDER BY name ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    # --- Email Logs & Idempotency ---
    def has_sent_idempotency_key(self, key: str) -> bool:
        if not key:
            return False
        with self.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM email_logs WHERE idempotency_key = ?", (key,)
            ).fetchone()
            return row is not None

    def has_message_id(self, message_id: str, direction: str | None = None) -> bool:
        if not message_id:
            return False
        with self.connect() as conn:
            if direction:
                row = conn.execute(
                    "SELECT 1 FROM email_logs WHERE message_id = ? AND direction = ?",
                    (message_id, direction),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT 1 FROM email_logs WHERE message_id = ?", (message_id,)
                ).fetchone()
            return row is not None

    def log_email(
        self,
        *,
        direction: str,
        message_id: str | None,
        thread_id: str | None,
        in_reply_to: str | None,
        sender: str,
        recipient: str,
        original_recipient: str | None,
        subject: str,
        body: str,
        status: str,
        idempotency_key: str | None = None,
    ) -> int:
        now = self._now_iso()
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO email_logs (
                    direction, message_id, thread_id, in_reply_to,
                    sender, recipient, original_recipient, subject, body,
                    status, idempotency_key, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    direction,
                    message_id,
                    thread_id,
                    in_reply_to,
                    sender.strip().lower(),
                    recipient.strip().lower(),
                    (original_recipient or "").strip().lower() or None,
                    subject,
                    body,
                    status,
                    idempotency_key,
                    now,
                ),
            )
            return int(cur.lastrowid)

    def get_short_term_memory(self, days: int = 7, thread_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        cutoff = (datetime.now(self.tz) - timedelta(days=days)).isoformat()
        with self.connect() as conn:
            if thread_id:
                rows = conn.execute(
                    """
                    SELECT * FROM email_logs
                    WHERE created_at >= ? AND thread_id = ?
                    ORDER BY created_at DESC LIMIT ?
                    """,
                    (cutoff, thread_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM email_logs
                    WHERE created_at >= ?
                    ORDER BY created_at DESC LIMIT ?
                    """,
                    (cutoff, limit),
                ).fetchall()
            return [dict(r) for r in rows]

    # --- Thread Reply Rate Limiting (max 3/thread/day) ---
    def get_thread_reply_count_today(self, thread_id: str) -> int:
        today = datetime.now(self.tz).strftime("%Y-%m-%d")
        with self.connect() as conn:
            row = conn.execute(
                "SELECT count FROM thread_reply_counts WHERE thread_id = ? AND reply_date = ?",
                (thread_id, today),
            ).fetchone()
            return int(row["count"]) if row else 0

    def increment_thread_reply_count_today(self, thread_id: str) -> int:
        today = datetime.now(self.tz).strftime("%Y-%m-%d")
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO thread_reply_counts (thread_id, reply_date, count)
                VALUES (?, ?, 1)
                ON CONFLICT(thread_id, reply_date) DO UPDATE SET count = count + 1
                """,
                (thread_id, today),
            )
            row = conn.execute(
                "SELECT count FROM thread_reply_counts WHERE thread_id = ? AND reply_date = ?",
                (thread_id, today),
            ).fetchone()
            return int(row["count"])

    # --- Tasks ---
    def create_task(
        self,
        *,
        owner_email: str,
        title: str,
        deadline: str,
        task_type: str = "short_term",
        status: str = "pending",
    ) -> int:
        now = self._now_iso()
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO tasks (owner_email, title, deadline, status, task_type, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (owner_email.strip().lower(), title.strip(), deadline, status, task_type, now, now),
            )
            return int(cur.lastrowid)

    def get_task(self, task_id: int) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return dict(row) if row else None

    def list_tasks(
        self,
        *,
        owner_email: str | None = None,
        statuses: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        query = "SELECT * FROM tasks WHERE 1=1"
        params: list[Any] = []
        if owner_email:
            query += " AND owner_email = ?"
            params.append(owner_email.strip().lower())
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            query += f" AND status IN ({placeholders})"
            params.extend(statuses)
        query += " ORDER BY deadline ASC"
        with self.connect() as conn:
            rows = conn.execute(query, params).fetchall()
            return [dict(r) for r in rows]

    def update_task_status(self, task_id: int, status: str) -> bool:
        now = self._now_iso()
        completed_at = now if status == "done" else None
        with self.connect() as conn:
            cur = conn.execute(
                """
                UPDATE tasks
                SET status = ?,
                    completed_at = COALESCE(?, completed_at),
                    updated_at = ?
                WHERE id = ?
                """,
                (status, completed_at, now, task_id),
            )
            return cur.rowcount > 0

    def mark_task_reminded(self, task_id: int) -> None:
        now = self._now_iso()
        with self.connect() as conn:
            conn.execute(
                "UPDATE tasks SET last_reminded_at = ?, updated_at = ? WHERE id = ?",
                (now, now, task_id),
            )

    def mark_task_followed_up(self, task_id: int) -> None:
        now = self._now_iso()
        with self.connect() as conn:
            conn.execute(
                "UPDATE tasks SET last_followup_at = ?, updated_at = ? WHERE id = ?",
                (now, now, task_id),
            )

    # --- Long-Term Memory (HR-only) ---
    def record_long_term_memory(
        self,
        employee_email: str,
        event_type: str,
        summary: str,
        details: dict[str, Any] | None = None,
    ) -> int:
        now = self._now_iso()
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO long_term_memory (employee_email, event_type, summary, details_json, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    employee_email.strip().lower(),
                    event_type,
                    summary,
                    json.dumps(details or {}),
                    now,
                ),
            )
            return int(cur.lastrowid)

    def get_long_term_memory(self, employee_email: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        with self.connect() as conn:
            if employee_email:
                rows = conn.execute(
                    """
                    SELECT * FROM long_term_memory
                    WHERE employee_email = ?
                    ORDER BY created_at DESC LIMIT ?
                    """,
                    (employee_email.strip().lower(), limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM long_term_memory ORDER BY created_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]

    # --- HR Approvals ---
    def create_hr_approval(
        self, approval_type: str, payload: dict[str, Any], message_id: str | None = None
    ) -> int:
        now = self._now_iso()
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO hr_approvals (approval_type, payload_json, status, message_id, requested_at)
                VALUES (?, ?, 'pending', ?, ?)
                """,
                (approval_type, json.dumps(payload), message_id, now),
            )
            return int(cur.lastrowid)

    def get_latest_pending_approval(self, approval_type: str | None = None) -> dict[str, Any] | None:
        with self.connect() as conn:
            if approval_type:
                row = conn.execute(
                    """
                    SELECT * FROM hr_approvals
                    WHERE status = 'pending' AND approval_type = ?
                    ORDER BY requested_at DESC LIMIT 1
                    """,
                    (approval_type,),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT * FROM hr_approvals
                    WHERE status = 'pending'
                    ORDER BY requested_at DESC LIMIT 1
                    """
                ).fetchone()
            return dict(row) if row else None

    def resolve_hr_approval(self, approval_id: int, status: str) -> None:
        now = self._now_iso()
        with self.connect() as conn:
            conn.execute(
                "UPDATE hr_approvals SET status = ?, resolved_at = ? WHERE id = ?",
                (status, now, approval_id),
            )

    # --- Events ---
    def upsert_event(
        self,
        *,
        google_event_id: str,
        title: str,
        start_time: str,
        end_time: str,
        attendees: list[str],
        meet_link: str,
        meet_space_name: str,
        access_type: str,
        organizer_email: str,
        status: str = "scheduled",
    ) -> int:
        now = self._now_iso()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO events (
                    google_event_id, title, start_time, end_time, attendees_json,
                    meet_link, meet_space_name, access_type, organizer_email,
                    status, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(google_event_id) DO UPDATE SET
                    title = excluded.title,
                    start_time = excluded.start_time,
                    end_time = excluded.end_time,
                    attendees_json = excluded.attendees_json,
                    meet_link = excluded.meet_link,
                    meet_space_name = excluded.meet_space_name,
                    access_type = excluded.access_type,
                    status = excluded.status,
                    reminder_sent_at = NULL,
                    updated_at = excluded.updated_at
                """,
                (
                    google_event_id,
                    title,
                    start_time,
                    end_time,
                    json.dumps([a.strip().lower() for a in attendees]),
                    meet_link,
                    meet_space_name,
                    access_type,
                    organizer_email.strip().lower(),
                    status,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT id FROM events WHERE google_event_id = ?", (google_event_id,)
            ).fetchone()
            return int(row["id"])

    def get_event_by_google_id(self, google_event_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM events WHERE google_event_id = ?", (google_event_id,)
            ).fetchone()
            return dict(row) if row else None

    def list_scheduled_events(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM events WHERE status = 'scheduled' ORDER BY start_time ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def mark_event_reminded(self, event_id: int) -> None:
        now = self._now_iso()
        with self.connect() as conn:
            conn.execute(
                "UPDATE events SET reminder_sent_at = ?, updated_at = ? WHERE id = ?",
                (now, now, event_id),
            )

    def cancel_event(self, google_event_id: str) -> bool:
        now = self._now_iso()
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE events SET status = 'cancelled', updated_at = ? WHERE google_event_id = ?",
                (now, google_event_id),
            )
            return cur.rowcount > 0

    # --- App State ---
    def get_state(self, key: str, default: str | None = None) -> str | None:
        with self.connect() as conn:
            row = conn.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row else default

    def set_state(self, key: str, value: str) -> None:
        now = self._now_iso()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO app_state (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (key, value, now),
            )

    # --- Custom Rules (per-user & global) ---
    def add_rule(
        self,
        *,
        scope: str,
        rule_text: str,
        created_by: str,
        owner_email: str | None = None,
    ) -> int:
        now = self._now_iso()
        owner_norm = owner_email.strip().lower() if owner_email else None
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO rules (scope, owner_email, rule_text, created_by, active, created_at)
                VALUES (?, ?, ?, ?, 1, ?)
                """,
                (scope, owner_norm, rule_text.strip(), created_by.strip().lower(), now),
            )
            return int(cur.lastrowid)

    def get_effective_rules(self, user_email: str | None = None) -> list[dict[str, Any]]:
        norm = (user_email or "").strip().lower()
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM rules
                WHERE active = 1 AND (scope = 'global' OR (scope = 'user' AND owner_email = ?))
                ORDER BY id ASC
                """,
                (norm,),
            ).fetchall()
            return [dict(r) for r in rows]

    # --- Scheduled Emails ---
    def schedule_email(
        self,
        *,
        recipient: str,
        subject: str,
        body: str,
        send_at: str,
        created_by: str,
    ) -> int:
        now = self._now_iso()
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO scheduled_emails (recipient, subject, body, send_at, created_by, status, created_at)
                VALUES (?, ?, ?, ?, ?, 'pending', ?)
                """,
                (recipient.strip().lower(), subject.strip(), body.strip(), send_at, created_by.strip().lower(), now),
            )
            return int(cur.lastrowid)

    def get_due_scheduled_emails(self, now_iso: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM scheduled_emails
                WHERE status = 'pending' AND send_at <= ?
                ORDER BY send_at ASC
                """,
                (now_iso,),
            ).fetchall()
            return [dict(r) for r in rows]

    def mark_scheduled_email_status(self, scheduled_id: int, status: str) -> None:
        now = self._now_iso()
        sent_at = now if status == "sent" else None
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE scheduled_emails
                SET status = ?, sent_at = COALESCE(?, sent_at)
                WHERE id = ?
                """,
                (status, sent_at, scheduled_id),
            )
