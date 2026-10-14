"""Local mailbox state and bodies; independent of chat history and JSON."""

import json
import sqlite3
from contextlib import closing
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS mail_messages (
    mailbox TEXT NOT NULL,
    uid INTEGER NOT NULL,
    message_id TEXT NOT NULL,
    from_address TEXT NOT NULL,
    from_name TEXT NOT NULL,
    subject TEXT NOT NULL,
    received_at TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    to_addresses TEXT NOT NULL,
    text_body TEXT NOT NULL,
    html_body TEXT,
    attachments_json TEXT NOT NULL,
    PRIMARY KEY (mailbox, uid)
);
"""


AI_COLUMNS = {
    "ai_category": "TEXT", "ai_priority": "TEXT", "ai_summary": "TEXT",
    "ai_suggested_action": "TEXT", "ai_analyzed_at": "TEXT", "ai_model": "TEXT",
    "telegram_presented_at": "TEXT", "ai_requested": "INTEGER NOT NULL DEFAULT 0",
}


DRAFT_COLUMNS = {
    "reply_draft": "TEXT", "reply_drafted_at": "TEXT", "reply_model": "TEXT",
    "reply_requested": "INTEGER NOT NULL DEFAULT 0",
}


DELIVERY_COLUMNS = {"delivery_requested": "INTEGER NOT NULL DEFAULT 0"}
TASK_COLUMNS = {"task_requested": "INTEGER NOT NULL DEFAULT 0", "task_extracted_at": "TEXT", "task_model": "TEXT"}


class MailStore:
    def __init__(self, path: Path):
        self.path = path

    def _connect(self):
        connection = sqlite3.connect(self.path, timeout=0.5)
        try:
            connection.executescript(SCHEMA)
            columns = {row[1] for row in connection.execute("PRAGMA table_info(mail_messages)")}
            migration_columns = AI_COLUMNS | DRAFT_COLUMNS | DELIVERY_COLUMNS | TASK_COLUMNS
            if not migration_columns.keys() <= columns:
                with connection:
                    connection.execute("BEGIN IMMEDIATE")
                    columns = {row[1] for row in connection.execute("PRAGMA table_info(mail_messages)")}
                    for name, sql_type in migration_columns.items():
                        if name not in columns:
                            connection.execute(f"ALTER TABLE mail_messages ADD COLUMN {name} {sql_type}")
        except Exception:
            connection.close()
            raise
        return connection

    def known_uids(self, mailbox: str) -> set[int]:
        with closing(self._connect()) as connection:
            return {row[0] for row in connection.execute(
                "SELECT uid FROM mail_messages WHERE mailbox = ?", (mailbox,),
            )}

    def save_new(self, mailbox: str, messages: list, *, request_analysis: bool = False) -> list:
        new = []
        with closing(self._connect()) as connection, connection:
            for message in messages:
                cursor = connection.execute(
                    """INSERT OR IGNORE INTO mail_messages
                    (mailbox, uid, message_id, from_address, from_name, subject,
                     received_at, fetched_at, to_addresses, text_body, html_body,
                     attachments_json, ai_requested, delivery_requested)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)""",
                    (mailbox, message.uid, message.message_id, message.from_address,
                     message.from_name, message.subject, message.date,
                     datetime.now(timezone.utc).isoformat(), message.to,
                     message.text_body, message.html_body,
                     json.dumps([asdict(item) for item in message.attachments], ensure_ascii=False), int(request_analysis)),
                )
                if cursor.rowcount:
                    new.append(message)
        return new

    def pending(self, mailbox: str, limit: int = 10, *, preferred_uids=(), include_drafts: bool = False, include_tasks: bool = False) -> list[dict]:
        with closing(self._connect()) as connection:
            connection.row_factory = sqlite3.Row
            draft_condition = ""
            if include_drafts:
                # Only explicitly requested drafts retry; migrated rows stay idle.
                draft_condition = " OR (reply_requested = 1 AND reply_drafted_at IS NULL)"
            if include_tasks:
                draft_condition += " OR (task_requested = 1 AND task_extracted_at IS NULL)"
            order = "fetched_at, uid"
            preferred = tuple(preferred_uids)
            if preferred:
                placeholders = ",".join("?" for _ in preferred)
                order = f"CASE WHEN uid IN ({placeholders}) THEN 0 ELSE 1 END, " + order
            return [dict(row) for row in connection.execute(
                f"""SELECT * FROM mail_messages WHERE mailbox = ? AND ai_requested = 1
                AND (ai_analyzed_at IS NULL OR telegram_presented_at IS NULL{draft_condition})
                ORDER BY {order} LIMIT ?""", (mailbox, *preferred, limit),
            )]

    def save_analysis(self, mailbox: str, uid: int, analysis, model: str) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                """UPDATE mail_messages SET ai_category=?, ai_priority=?, ai_summary=?,
                ai_suggested_action=?, ai_analyzed_at=?, ai_model=?, telegram_presented_at=NULL
                WHERE mailbox=? AND uid=? AND ai_analyzed_at IS NULL""",
                (analysis.category, analysis.priority, analysis.summary,
                 analysis.suggested_action, datetime.now(timezone.utc).isoformat(), model, mailbox, uid),
            )

    def mark_presented(self, mailbox: str, uid: int) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                "UPDATE mail_messages SET telegram_presented_at=? WHERE mailbox=? AND uid=?",
                (datetime.now(timezone.utc).isoformat(), mailbox, uid),
            )

    def save_reply_draft(self, mailbox: str, uid: int, draft, model: str) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                """UPDATE mail_messages SET reply_draft=?, reply_drafted_at=?, reply_model=?, telegram_presented_at=NULL
                WHERE mailbox=? AND uid=? AND ai_requested=1 AND ai_category='question'
                AND reply_drafted_at IS NULL""",
                (draft.reply_text, datetime.now(timezone.utc).isoformat(), model, mailbox, uid),
            )

    def request_reply_draft(self, mailbox: str, uid: int) -> None:
        with closing(self._connect()) as connection, connection:
            connection.execute(
                """UPDATE mail_messages SET reply_requested=1
                WHERE mailbox=? AND uid=? AND ai_requested=1 AND ai_category='question'""",
                (mailbox, uid),
            )


    def pending_delivery(self, mailbox: str, limit: int = 10, *, preferred_uids=()) -> list[dict]:
        with closing(self._connect()) as connection:
            connection.row_factory = sqlite3.Row
            preferred = tuple(preferred_uids)
            order = "fetched_at, uid"
            if preferred:
                placeholders = ",".join("?" for _ in preferred)
                order = f"CASE WHEN uid IN ({placeholders}) THEN 0 ELSE 1 END, " + order
            return [dict(row) for row in connection.execute(
                f"""SELECT * FROM mail_messages WHERE mailbox=? AND delivery_requested=1
                AND telegram_presented_at IS NULL ORDER BY {order} LIMIT ?""",
                (mailbox, *preferred, limit),
            )]


    def request_task_extraction(self, mailbox, uid):
        with closing(self._connect()) as connection, connection:
            connection.execute("""UPDATE mail_messages SET task_requested=1
                                WHERE mailbox=? AND uid=? AND ai_requested=1 AND ai_category='task'""", (mailbox, uid))

    def mark_tasks_extracted(self, mailbox, uid, extracted_at, model):
        with closing(self._connect()) as connection, connection:
            connection.execute("""UPDATE mail_messages SET task_extracted_at=?, task_model=?, telegram_presented_at=NULL
                                WHERE mailbox=? AND uid=? AND ai_requested=1 AND ai_category='task'
                                AND task_extracted_at IS NULL""", (extracted_at, model, mailbox, uid))
