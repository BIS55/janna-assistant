"""Schema-constrained extraction of actions from one saved task email."""

import json
from dataclasses import asdict, dataclass
from datetime import date, timedelta, timezone
from email.utils import parsedate_to_datetime
from importlib.resources import files
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .mail_content import MailContent

PRIORITIES = {"low", "normal", "high"}
LIMIT = 10
ITEM_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {
        "title": {"type": "string", "minLength": 1, "maxLength": 250},
        "description": {"type": "string", "maxLength": 3000},
        "priority": {"type": "string", "enum": sorted(PRIORITIES)},
        "due_date": {"type": ["string", "null"], "pattern": r"^\d{4}-\d{2}-\d{2}$"},
        "due_text": {"type": ["string", "null"], "maxLength": 500},
    },
    "required": ["title", "description", "priority", "due_date", "due_text"],
}
SCHEMA = {"type": "object", "additionalProperties": False,
          "properties": {"tasks": {"type": "array", "maxItems": LIMIT, "items": ITEM_SCHEMA}},
          "required": ["tasks"]}


def reference_date(value):
    try:
        parsed = parsedate_to_datetime(value)
        if parsed.tzinfo is None:
            return None
        try:
            zone = ZoneInfo("Europe/Moscow")
        except ZoneInfoNotFoundError:
            zone = timezone(timedelta(hours=3))
        return parsed.astimezone(zone).date().isoformat()
    except (ValueError, TypeError, OverflowError):
        return None


def _object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate extraction field")
        result[key] = value
    return result


@dataclass(frozen=True)
class TaskItem:
    title: str
    description: str
    priority: str
    due_date: str | None
    due_text: str | None

    @classmethod
    def from_dict(cls, value):
        if not isinstance(value, dict) or set(value) != set(ITEM_SCHEMA["required"]):
            raise ValueError("Invalid task fields")
        for key, maximum in (("title", 250), ("description", 3000)):
            if not isinstance(value[key], str) or len(value[key]) > maximum:
                raise ValueError("Invalid task text")
            value[key].encode("utf-8")
        if not value["title"].strip() or value["priority"] not in PRIORITIES:
            raise ValueError("Invalid task title or priority")
        deadline, wording = value["due_date"], value["due_text"]
        if wording is not None:
            if not isinstance(wording, str) or not wording.strip() or len(wording) > 500:
                raise ValueError("Invalid deadline wording")
            wording.encode("utf-8")
        if deadline is not None:
            if not isinstance(deadline, str) or date.fromisoformat(deadline).isoformat() != deadline or wording is None:
                raise ValueError("Invalid task deadline")
            vague = {"на следующей неделе", "в ближайшее время", "когда будет возможность", "как можно скорее"}
            if wording.strip().lower().rstrip(".! ") in vague:
                raise ValueError("Vague deadline cannot have an exact date")
        return cls(**value)


@dataclass(frozen=True)
class TaskExtraction:
    tasks: tuple[TaskItem, ...]

    @classmethod
    def from_dict(cls, value):
        if not isinstance(value, dict) or set(value) != {"tasks"} or not isinstance(value["tasks"], list) or len(value["tasks"]) > LIMIT:
            raise ValueError("Invalid task extraction")
        return cls(tuple(TaskItem.from_dict(item) for item in value["tasks"]))


class TaskExtractor(MailContent):
    def __init__(self, client, model, *, sensitive_values=()):
        super().__init__(sensitive_values=sensitive_values)
        self.client = client
        self.model = model
        self.instructions = files("english_tony_bot").joinpath("prompts/task_extractor.txt").read_text(encoding="utf-8")

    async def extract(self, mail, analysis):
        if analysis.category != "task" or mail["ai_requested"] != 1:
            raise ValueError("Extraction requires a current task email")
        payload = self.payload(mail)
        payload["analysis"] = {key: self._clean(value, 1200) for key, value in asdict(analysis).items()}
        payload["reference_date"] = reference_date(mail["received_at"])
        response = await self.client.responses.create(
            model=self.model, instructions=self.instructions,
            input=[{"role": "user", "content": [{"type": "input_text", "text": json.dumps(payload, ensure_ascii=False)}]}],
            text={"format": {"type": "json_schema", "name": "task_extraction", "strict": True, "schema": SCHEMA}},
            tools=[], store=False, max_output_tokens=10000,
        )
        if response.status != "completed":
            raise ValueError("Incomplete task extraction")
        extraction = TaskExtraction.from_dict(json.loads(response.output_text, object_pairs_hook=_object))
        cleaned = []
        for item in extraction.tasks:
            if item.due_date and payload["reference_date"] is None and item.due_date[:4] not in item.due_text:
                raise ValueError("Deadline year requires an explicit reference")
            value = asdict(item)
            for field in ("title", "description", "due_text"):
                if value[field] is not None:
                    value[field] = self._clean(value[field], 3000 if field == "description" else 500 if field == "due_text" else 250)
            cleaned.append(TaskItem.from_dict(value))
        return TaskExtraction(tuple(cleaned))
