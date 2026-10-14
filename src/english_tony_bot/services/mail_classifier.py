"""Stateless, schema-constrained classification of untrusted stored email."""

import json
from dataclasses import dataclass
from importlib.resources import files

from .mail_content import MailContent, TEXT_LIMIT

CATEGORIES = {"question", "task", "information", "irrelevant"}
PRIORITIES = {"low", "normal", "high"}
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


class MailClassifier(MailContent):
    def __init__(self, client, model: str, *, sensitive_values=()):
        super().__init__(sensitive_values=sensitive_values)
        self.client = client
        self.model = model
        self.instructions = files("english_tony_bot").joinpath("prompts/mail_classifier.txt").read_text(encoding="utf-8")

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
