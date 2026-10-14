"""Explicit public DTOs; mailbox identifiers never cross the API boundary."""

from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator
from ..services.task_fields import validate_fields

Status = Literal["new", "in_progress", "waiting", "done", "cancelled"]
TaskFilter = Literal["all", "today", "overdue", "upcoming", "no_date", "in_progress", "waiting", "done", "cancelled"]


class TaskView(BaseModel):
    id: int
    title: str
    description: str
    status: Status
    priority: Literal["low", "normal", "high"]
    due_date: str | None
    due_text: str | None
    created_at: str
    updated_at: str
    completed_at: str | None
    source_type: str
    source_subject: str | None
    source_sender: str | None


class StatusChange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    status: Status
    expected_updated_at: str | None = Field(default=None, min_length=1, max_length=64)


class TaskList(BaseModel):
    tasks: list[TaskView]
    total: int


class Dashboard(BaseModel):
    active: int
    overdue: int
    today: int
    in_progress: int
    waiting: int


class TaskCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    title: str
    description: str = ""
    priority: Literal["low", "normal", "high"] = "normal"
    due_date: str | None = None

    @model_validator(mode="before")
    @classmethod
    def normalize(cls, data):
        if isinstance(data, dict):
            # Validate only editable fields here; Pydantic rejects any extras.
            fields = {k: v for k, v in data.items() if k in {'title', 'description', 'priority', 'due_date'}}
            return {**data, **validate_fields(fields)}
        return data


class TaskEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    title: str = None
    description: str = None
    priority: Literal["low", "normal", "high"] = None
    due_date: str | None = None
    expected_updated_at: str = Field(min_length=1, max_length=64)

    @model_validator(mode="before")
    @classmethod
    def normalize(cls, data):
        if isinstance(data, dict):
            fields = {k: v for k, v in data.items() if k in {'title', 'description', 'priority', 'due_date'}}
            return {**data, **validate_fields(fields)}
        return data
