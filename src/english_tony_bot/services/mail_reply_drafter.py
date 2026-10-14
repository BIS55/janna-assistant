"""Independent, stateless generation of a human-reviewed question reply."""

import json
from dataclasses import asdict, dataclass
from importlib.resources import files

from .mail_content import MailContent

MAX_DRAFT_LENGTH = 5000
SCHEMA = {
    "type": "object", "additionalProperties": False,
    "properties": {"reply_text": {"type": "string", "minLength": 1, "maxLength": MAX_DRAFT_LENGTH}},
    "required": ["reply_text"],
}


@dataclass(frozen=True)
class MailReplyDraft:
    reply_text: str

    @classmethod
    def from_dict(cls, value):
        if (not isinstance(value, dict) or set(value) != {"reply_text"}
                or not isinstance(value["reply_text"], str)
                or not value["reply_text"].strip()
                or len(value["reply_text"]) > MAX_DRAFT_LENGTH):
            raise ValueError("Invalid reply draft")
        value["reply_text"].encode("utf-8")
        return cls(value["reply_text"])


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate draft field")
        result[key] = value
    return result


class MailReplyDrafter(MailContent):
    def __init__(self, client, model: str, *, signature: str, sensitive_values=()):
        super().__init__(sensitive_values=sensitive_values)
        self.client = client
        self.model = model
        self.signature = self._clean(signature, len(signature) + 100).strip()
        self.instructions = files("english_tony_bot").joinpath("prompts/mail_reply_drafter.txt").read_text(encoding="utf-8")

    def draft_payload(self, mail, analysis):
        payload = self.payload(mail)
        payload.pop("sender")
        payload["from_name"] = self._clean(mail["from_name"], 250)
        payload["from_address"] = self._clean(mail["from_address"], 250)
        payload.update({name: self._clean(value, 1200) for name, value in asdict(analysis).items()})
        return payload

    async def draft(self, mail, analysis) -> MailReplyDraft:
        if analysis.category != "question" or mail["ai_requested"] != 1:
            raise ValueError("Draft requires an eligible question")
        if len(self.signature) > MAX_DRAFT_LENGTH - 10:
            raise ValueError("Reply signature too long")
        response = await self.client.responses.create(
            model=self.model, instructions=self.instructions,
            input=[{"role": "user", "content": [{"type": "input_text", "text": json.dumps(self.draft_payload(mail, analysis), ensure_ascii=False)}]}],
            text={"format": {"type": "json_schema", "name": "mail_reply_draft", "strict": True, "schema": SCHEMA}},
            tools=[], store=False, max_output_tokens=4096,
        )
        if response.status != "completed":
            raise ValueError("Incomplete reply draft")
        result = MailReplyDraft.from_dict(json.loads(response.output_text, object_pairs_hook=_unique_object))
        body = self._clean(result.reply_text, MAX_DRAFT_LENGTH).strip()
        if self.signature:
            if body.endswith(self.signature):
                body = body[:-len(self.signature)].rstrip()
            budget = MAX_DRAFT_LENGTH - len(self.signature) - 2
            if len(body) > budget:
                body = body[:budget - 1].rstrip() + "…"
            body = f"{body}\n\n{self.signature}"
        return MailReplyDraft.from_dict({"reply_text": body})
