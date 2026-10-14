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


class MailStore:
    def __init__(self, path: Path):
        self.path = path

    def _connect(self):
        connection = sqlite3.connect(self.path, timeout=0.5)
        try:
            connection.executescript(SCHEMA)
        except Exception:
            connection.close()
            raise
        return connection

    def known_uids(self, mailbox: str) -> set[int]:
        with closing(self._connect()) as connection:
            return {row[0] for row in connection.execute(
                "SELECT uid FROM mail_messages WHERE mailbox = ?", (mailbox,),
            )}

    def save_new(self, mailbox: str, messages: list) -> list:
        new = []
        with closing(self._connect()) as connection, connection:
            for message in messages:
                cursor = connection.execute(
                    """INSERT OR IGNORE INTO mail_messages VALUES
                    (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (mailbox, message.uid, message.message_id, message.from_address,
                     message.from_name, message.subject, message.date,
                     datetime.now(timezone.utc).isoformat(), message.to,
                     message.text_body, message.html_body,
                     json.dumps([asdict(item) for item in message.attachments], ensure_ascii=False)),
                )
                if cursor.rowcount:
                    new.append(message)
        return new
