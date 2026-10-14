"""Stateless, schema-constrained classification of untrusted stored email."""

import json
from dataclasses import dataclass
from html.parser import HTMLParser
from importlib.resources import files

CATEGORIES = {"question", "task", "information", "irrelevant"}
PRIORITIES = {"low", "normal", "high"}
TEXT_LIMIT = 20_000
RESULT_LIMIT = 1_200
SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "category": {"type": "string", "enum": sorted(CATEGORIES)},
        "priority": {"type": "string", "enum": sorted(PRIORITIES)},
        "summary": {"type": "string", "minLength": 1, "maxLength": RESULT_LIMIT},
        "suggested_action": {"type": "string", "minLength": 1, "maxLength": RESULT_LIMIT},
    },
    "required": ["category", "priority", "summary", "suggested_action"],
}


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate analysis field")
        result[key] = value
    return result


@dataclass(frozen=True)
class MailAnalysis:
    category: str
    priority: str
    summary: str
    suggested_action: str

    @classmethod
    def from_dict(cls, value):
        if not isinstance(value, dict) or set(value) != set(SCHEMA["required"]):
            raise ValueError("Invalid mail analysis fields")
        if any(not isinstance(item, str) for item in value.values()):
            raise ValueError("Invalid mail analysis types")
        if value["category"] not in CATEGORIES or value["priority"] not in PRIORITIES:
            raise ValueError("Invalid mail analysis enum")
        if any(not value[key].strip() or len(value[key]) > RESULT_LIMIT
               for key in ("summary", "suggested_action")):
            raise ValueError("Invalid mail analysis text")
        for item in value.values():
            item.encode("utf-8")  # Reject unpaired JSON surrogates before Telegram.
        return cls(**value)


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


class MailClassifier:
    def __init__(self, client, model: str, *, sensitive_values=()):
        self.client = client
        self.model = model
        self._sensitive_values = tuple(value for value in sensitive_values if isinstance(value, str) and value)
        self.instructions = files("english_tony_bot").joinpath("prompts/mail_classifier.txt").read_text(encoding="utf-8")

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

    async def classify(self, mail: dict) -> MailAnalysis:
        response = await self.client.responses.create(
            model=self.model,
            instructions=self.instructions,
            input=[{"role": "user", "content": [{"type": "input_text", "text": json.dumps(self.payload(mail), ensure_ascii=False)}]}],
            text={"format": {"type": "json_schema", "name": "mail_analysis", "strict": True, "schema": SCHEMA}},
            tools=[], store=False, max_output_tokens=2048,
        )
        if response.status != "completed":
            raise ValueError("Incomplete mail analysis")
        analysis = MailAnalysis.from_dict(json.loads(response.output_text, object_pairs_hook=_unique_object))
        return MailAnalysis(analysis.category, analysis.priority,
                            self._clean(analysis.summary, RESULT_LIMIT),
                            self._clean(analysis.suggested_action, RESULT_LIMIT))
