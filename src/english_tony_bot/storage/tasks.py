"""Persistent shared task workspace and atomic extraction receipts."""

import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 title TEXT NOT NULL, description TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'new' CHECK(status IN ('new','in_progress','waiting','done','cancelled')),
 priority TEXT NOT NULL CHECK(priority IN ('low','normal','high')),
 due_date TEXT, due_text TEXT,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL, completed_at TEXT,
 source_type TEXT NOT NULL, source_mailbox TEXT, source_mail_uid INTEGER, source_item_index INTEGER,
 source_subject TEXT, source_sender TEXT,
 CHECK(source_type != 'email' OR (source_mailbox IS NOT NULL AND source_mail_uid IS NOT NULL
       AND source_item_index IS NOT NULL AND source_item_index >= 0)),
 UNIQUE(source_type, source_mailbox, source_mail_uid, source_item_index)
);
CREATE TABLE IF NOT EXISTS task_extractions (
 source_mailbox TEXT NOT NULL, source_mail_uid INTEGER NOT NULL,
 extracted_at TEXT NOT NULL, model TEXT NOT NULL,
 PRIMARY KEY(source_mailbox, source_mail_uid)
);
CREATE INDEX IF NOT EXISTS tasks_active ON tasks(status, due_date);
"""


class TaskStore:
    def __init__(self, path: Path, *, sensitive_values=()):
        self.path = path
        self._sensitive = tuple(value for value in sensitive_values if isinstance(value, str) and value)

    def _clean(self, value):
        for secret in self._sensitive:
            value = value.replace(secret, "[REDACTED]")
        return value

    def _connect(self):
        connection = sqlite3.connect(self.path, timeout=5.0)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA busy_timeout=5000")
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript(SCHEMA)
        except Exception:
            connection.close()
            raise
        return connection

    @staticmethod
    def _cached(connection, mailbox, uid):
        row = connection.execute("SELECT * FROM task_extractions WHERE source_mailbox=? AND source_mail_uid=?", (mailbox, uid)).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["tasks"] = [dict(task) for task in connection.execute(
            "SELECT * FROM tasks WHERE source_type='email' AND source_mailbox=? AND source_mail_uid=? ORDER BY source_item_index", (mailbox, uid),
        )]
        return result

    def cached(self, mailbox, uid):
        with closing(self._connect()) as connection:
            return self._cached(connection, mailbox, uid)

    def save_extraction(self, mailbox, mail, extraction, model):
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            cached = self._cached(connection, mailbox, mail["uid"])
            if cached is not None:
                return cached
            now = datetime.now(timezone.utc).isoformat()
            sender = f"{mail['from_name']} <{mail['from_address']}>" if mail["from_name"] else mail["from_address"]
            for index, item in enumerate(extraction.tasks):
                connection.execute(
                    """INSERT INTO tasks
                    (title, description, status, priority, due_date, due_text, created_at, updated_at,
                     source_type, source_mailbox, source_mail_uid, source_item_index, source_subject, source_sender)
                    VALUES (?,?,'new',?,?,?,?,?,'email',?,?,?,?,?)
                    ON CONFLICT(source_type,source_mailbox,source_mail_uid,source_item_index) DO NOTHING""",
                    (self._clean(item.title), self._clean(item.description), item.priority,
                     item.due_date, self._clean(item.due_text) if item.due_text else None, now, now,
                     mailbox, mail["uid"], index, self._clean(mail["subject"])[:500], self._clean(sender)[:500]),
                )
            connection.execute("INSERT INTO task_extractions VALUES (?,?,?,?)", (mailbox, mail["uid"], now, model))
            return self._cached(connection, mailbox, mail["uid"])

    def active(self, today: str, limit=50):
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN")
            total = connection.execute("SELECT COUNT(*) FROM tasks WHERE status NOT IN ('done','cancelled')").fetchone()[0]
            rows = connection.execute(
                """SELECT * FROM tasks WHERE status NOT IN ('done','cancelled')
                ORDER BY CASE WHEN due_date < ? THEN 0 WHEN due_date = ? THEN 1
                WHEN due_date IS NOT NULL THEN 2 ELSE 3 END, due_date, id LIMIT ?""", (today, today, limit),
            ).fetchall()
            return [dict(row) for row in rows], total

    def get(self, task_id):
        with closing(self._connect()) as connection:
            row = connection.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            return dict(row) if row else None

    def done(self, task_id):
        with closing(self._connect()) as connection, connection:
            now = datetime.now(timezone.utc).isoformat()
            connection.execute("""UPDATE tasks SET status='done', updated_at=?, completed_at=?
                                WHERE id=? AND status NOT IN ('done','cancelled')""", (now, now, task_id))
            row = connection.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            return dict(row) if row else None


    def filtered(self, today, task_filter="all", limit=50):
        predicates = {
            "all": "1=1", "today": "due_date = :today", "overdue": "due_date < :today",
            "upcoming": "due_date > :today", "no_date": "due_date IS NULL",
            "in_progress": "status = 'in_progress'", "waiting": "status = 'waiting'",
        }
        if task_filter not in predicates:
            raise ValueError("Invalid task filter")
        where = "status NOT IN ('done','cancelled') AND " + predicates[task_filter]
        params = {"today": today, "limit": max(1, min(limit, 100))}
        with closing(self._connect()) as connection, connection:
            connection.execute("BEGIN")
            total = connection.execute(f"SELECT COUNT(*) FROM tasks WHERE {where}", params).fetchone()[0]
            rows = connection.execute(
                f"""SELECT * FROM tasks WHERE {where} ORDER BY
                CASE WHEN due_date < :today THEN 0 WHEN due_date = :today THEN 1
                WHEN due_date IS NOT NULL THEN 2 ELSE 3 END, due_date, id LIMIT :limit""", params,
            ).fetchall()
            return [dict(row) for row in rows], total

    def dashboard(self, today):
        with closing(self._connect()) as connection:
            return dict(connection.execute(
                """SELECT COUNT(*) AS active,
                COUNT(CASE WHEN due_date < ? THEN 1 END) AS overdue,
                COUNT(CASE WHEN due_date = ? THEN 1 END) AS today,
                COUNT(CASE WHEN status='in_progress' THEN 1 END) AS in_progress,
                COUNT(CASE WHEN status='waiting' THEN 1 END) AS waiting
                FROM tasks WHERE status NOT IN ('done','cancelled')""", (today, today),
            ).fetchone())

    def set_status(self, task_id, status):
        if status not in {"new", "in_progress", "waiting", "done", "cancelled"}:
            raise ValueError("Invalid task status")
        with closing(self._connect()) as connection, connection:
            now = datetime.now(timezone.utc).isoformat()
            connection.execute(
                """UPDATE tasks SET status=?, updated_at=?, completed_at=?
                WHERE id=? AND status != ?""",
                (status, now, now if status == "done" else None, task_id, status),
            )
            row = connection.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            return dict(row) if row else None
