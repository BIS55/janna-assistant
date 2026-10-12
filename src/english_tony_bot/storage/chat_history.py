"""Best-effort SQLite history, independent of OpenAI conversation storage."""

import csv
import io
import logging
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    telegram_user_id INTEGER NOT NULL,
    telegram_username TEXT,
    chat_id INTEGER NOT NULL,
    conversation_id TEXT,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    message_type TEXT NOT NULL CHECK (message_type IN ('text', 'photo', 'document')),
    text TEXT,
    filename TEXT
);
CREATE INDEX IF NOT EXISTS messages_user_id ON messages (telegram_user_id, id);
"""


UPLOAD_COLUMNS = {
    "original_filename": "TEXT", "stored_path": "TEXT", "mime_type": "TEXT",
    "size_bytes": "INTEGER", "sha256": "TEXT",
}


def _migrate_upload_columns(connection):
    columns = {row[1] for row in connection.execute("PRAGMA table_info(messages)")}
    if not UPLOAD_COLUMNS.keys() <= columns:
        # Serialize migrations and recheck after locking for concurrent startups.
        connection.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in connection.execute("PRAGMA table_info(messages)")}
        for name, sql_type in UPLOAD_COLUMNS.items():
            if name not in columns:
                connection.execute(f"ALTER TABLE messages ADD COLUMN {name} {sql_type}")


class ChatHistory:
    def __init__(self, path: Path, *, sensitive_values: tuple[str, ...] = ()):
        self.path = path
        self._sensitive_values = tuple(value for value in sensitive_values if value)

    def _redact(self, value: str | None) -> str | None:
        if value is not None:
            for secret in self._sensitive_values:
                value = value.replace(secret, "[REDACTED]")
        return value

    def _run(self, operation):
        try:
            # A connection per operation permits use from worker threads. Recreate
            # the schema on each connection so a temporary startup failure recovers.
            with closing(sqlite3.connect(self.path, timeout=0.2)) as connection:
                with connection:
                    connection.executescript(SCHEMA)
                    _migrate_upload_columns(connection)
                    return operation(connection)
        except (sqlite3.Error, OSError) as error:
            logger.warning("Chat history unavailable (%s)", type(error).__name__)
            return None

    def initialize(self) -> bool:
        return self._run(lambda connection: True) is True

    def record(self, *, telegram_user_id: int, telegram_username: str | None,
               chat_id: int, conversation_id: str | None, role: str,
               message_type: str, text: str | None = None,
               filename: str | None = None, original_filename: str | None = None,
               stored_path: str | None = None, mime_type: str | None = None,
               size_bytes: int | None = None, sha256: str | None = None) -> bool:
        def insert(connection):
            connection.execute(
                """INSERT INTO messages
                (created_at, telegram_user_id, telegram_username, chat_id,
                 conversation_id, role, message_type, text, filename,
                 original_filename, stored_path, mime_type, size_bytes, sha256)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (datetime.now(timezone.utc).isoformat(), telegram_user_id,
                 self._redact(telegram_username), chat_id, conversation_id, role,
                 message_type, self._redact(text), self._redact(filename),
                 self._redact(original_filename), stored_path, mime_type, size_bytes, sha256),
            )
            return True
        return self._run(insert) is True

    def stats(self, telegram_user_id: int) -> dict | None:
        def select(connection):
            connection.row_factory = sqlite3.Row
            row = connection.execute(
                """SELECT
                COUNT(CASE WHEN role = 'user' THEN 1 END) AS user_messages,
                COUNT(CASE WHEN role = 'assistant' THEN 1 END) AS assistant_messages,
                COUNT(CASE WHEN role = 'user' AND message_type = 'text' THEN 1 END) AS text_requests,
                COUNT(CASE WHEN role = 'user' AND message_type = 'photo' THEN 1 END) AS photos,
                COUNT(CASE WHEN role = 'user' AND message_type = 'document' THEN 1 END) AS documents,
                MIN(CASE WHEN role = 'user' THEN created_at END) AS first_message,
                MAX(CASE WHEN role = 'user' THEN created_at END) AS last_message
                FROM messages WHERE telegram_user_id = ?""",
                (telegram_user_id,),
            ).fetchone()
            return dict(row)
        return self._run(select)

    def export_csv(self, telegram_user_id: int) -> bytes | None:
        def select(connection):
            rows = connection.execute(
                """SELECT created_at, role, message_type, text, filename, conversation_id,
                original_filename, stored_path, mime_type, size_bytes, sha256
                FROM messages WHERE telegram_user_id = ? ORDER BY id""",
                (telegram_user_id,),
            )
            output = io.StringIO(newline="")
            writer = csv.writer(output)
            writer.writerow(["timestamp", "role", "message_type", "text", "filename", "conversation_id", *UPLOAD_COLUMNS])
            for row in rows:
                # Prevent spreadsheet formula execution in exported user content.
                writer.writerow([
                    "'" + value if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")) else value
                    for value in row
                ])
            return output.getvalue().encode("utf-8-sig")
        return self._run(select)
