"""Bounded, allowlisted email payload shared by independent AI services."""

import json
from html.parser import HTMLParser

TEXT_LIMIT = 20_000


class _HTMLText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.blocked = []

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "template", "iframe", "object"}:
            self.blocked.append(tag)
        elif not self.blocked and tag in {"br", "p", "div", "li", "tr"}:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if self.blocked and self.blocked[-1] == tag:
            self.blocked.pop()
        elif not self.blocked and tag in {"p", "div", "li", "tr"}:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.blocked:
            self.parts.append(data)


def html_text(value: str) -> str:
    parser = _HTMLText()
    parser.feed(value)
    return "\n".join(line.strip() for line in "".join(parser.parts).splitlines() if line.strip())


class MailContent:
    def __init__(self, *, sensitive_values=()):
        self._sensitive_values = tuple(value for value in sensitive_values if isinstance(value, str) and value)

    def _clean(self, value: str, limit: int) -> str:
        for secret in self._sensitive_values:
            value = value.replace(secret, "[REDACTED]")
        return value[:limit]

    def payload(self, mail: dict) -> dict:
        has_plain = bool(mail["text_body"].strip())
        html = mail["html_body"] or ""
        body = mail["text_body"] if has_plain else html_text(html[:TEXT_LIMIT * 5])
        attachments = json.loads(mail["attachments_json"])
        # Explicit allowlist: no credentials, recipients, other messages, UID,
        # filesystem paths or internal state fields are added to the AI request.
        return {
            "sender": self._clean(f"{mail['from_name']} <{mail['from_address']}>", 500),
            "subject": self._clean(mail["subject"], 500),
            "text_body": self._clean(body, TEXT_LIMIT),
            "attachments": [
                {"filename": self._clean(item.get("filename") or "", 200),
                 "mime_type": self._clean(item["mime_type"], 100)}
                for item in attachments[:50]
            ],
            "truncated": (len(body) > TEXT_LIMIT or len(attachments) > 50 or len(mail["subject"]) > 500
                          or (not has_plain and len(html) > TEXT_LIMIT * 5)),
        }

