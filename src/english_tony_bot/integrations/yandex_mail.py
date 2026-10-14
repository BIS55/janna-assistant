"""Read-only TLS IMAP gateway. No SMTP or mailbox mutation operations."""

import imaplib
import json
import ssl
from dataclasses import dataclass
from email import policy
from email.parser import BytesParser
from email.utils import parseaddr


@dataclass(frozen=True)
class Attachment:
    filename: str | None
    mime_type: str
    size_bytes: int


@dataclass(frozen=True)
class MailMessage:
    uid: int
    message_id: str
    from_address: str
    from_name: str
    to: str
    subject: str
    date: str
    text_body: str
    html_body: str | None
    attachments: tuple[Attachment, ...]


def parse_message(uid: int, raw: bytes) -> MailMessage:
    message = BytesParser(policy=policy.default).parsebytes(raw)
    sender = str(message.get("From", ""))
    from_name, from_address = parseaddr(sender)
    plain, html, attachments = [], [], []
    def visit(part):
        if (part.get_content_disposition() == "attachment" or part.get_filename()
                or (part.get_content_disposition() == "inline" and part.get_content_maintype() != "text")):
            data = part.get_payload(decode=True)
            if data is None and part.is_multipart():
                data = b"".join(child.as_bytes() for child in part.iter_parts())
            attachments.append(Attachment(part.get_filename(), part.get_content_type(), len(data or b"")))
            return
        if part.is_multipart():
            for child in part.iter_parts():
                visit(child)
            return
        if part.get_content_type() not in {"text/plain", "text/html"}:
            return
        data = part.get_payload(decode=True) or b""
        try:
            text = data.decode(part.get_content_charset() or "utf-8", errors="replace")
        except LookupError:
            text = data.decode("utf-8", errors="replace")
        (plain if part.get_content_type() == "text/plain" else html).append(text)

    visit(message)
    return MailMessage(
        uid=uid, message_id=str(message.get("Message-ID", "")),
        from_address=from_address, from_name=from_name,
        to=str(message.get("To", "")), subject=str(message.get("Subject", "")),
        date=str(message.get("Date", "")), text_body="\n".join(plain),
        html_body="\n".join(html) or None, attachments=tuple(attachments),
    )


class YandexMailGateway:
    def __init__(self, *, host: str, port: int, username: str | None,
                 app_password: str | None):
        self.host = host
        self.port = port
        self.username = username
        self._app_password = app_password

    @staticmethod
    def _ok(result):
        if result[0] != "OK":
            raise RuntimeError("IMAP operation failed")
        return result[1]

    def fetch_new(self, known_uids, limit: int = 10) -> tuple[str, list[MailMessage]]:
        if not self.username or not self._app_password or not 1 <= self.port <= 65535:
            raise ValueError("Mail configuration incomplete")
        connection = imaplib.IMAP4_SSL(
            self.host, self.port, ssl_context=ssl.create_default_context(), timeout=20,
        )
        try:
            self._ok(connection.login(self.username, self._app_password))
            self._ok(connection.select("INBOX", readonly=True))
            status, validity = connection.response("UIDVALIDITY")
            if status != "UIDVALIDITY" or not validity or not validity[0]:
                raise RuntimeError("Missing UIDVALIDITY")
            uidvalidity = int(validity[0])
            # UID is scoped by account, mailbox and UIDVALIDITY, not by flags.
            mailbox = json.dumps([self.host, self.username, "INBOX", uidvalidity])
            seen = known_uids(mailbox)
            data = self._ok(connection.uid("SEARCH", None, "ALL"))
            uids = sorted({int(uid) for block in data if block for uid in block.split()})
            fresh = [uid for uid in uids if uid not in seen][:max(0, min(limit, 10))]
            messages = []
            for uid in fresh:
                data = self._ok(connection.uid("FETCH", str(uid), "(BODY.PEEK[])"))
                raw = next((item[1] for item in data if isinstance(item, tuple) and isinstance(item[1], bytes)), None)
                if raw is None:
                    raise RuntimeError("Missing message body")
                messages.append(parse_message(uid, raw))
            return mailbox, messages
        finally:
            # LOGOUT closes the session. Never CLOSE (which may expunge), STORE,
            # EXPUNGE, COPY or MOVE; BODY.PEEK does not set the Seen flag.
            try:
                connection.logout()
            except Exception:
                pass
