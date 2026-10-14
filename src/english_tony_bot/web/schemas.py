"""Explicit public DTOs; mailbox identifiers never cross the API boundary."""

from typing import Literal
from pydantic import BaseModel, ConfigDict

Status = Literal["new", "in_progress", "waiting", "done", "cancelled"]
TaskFilter = Literal["all", "today", "overdue", "upcoming", "no_date", "in_progress", "waiting"]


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


class TaskList(BaseModel):
    tasks: list[TaskView]
    total: int


class Dashboard(BaseModel):
    active: int
    overdue: int
    today: int
    in_progress: int
    waiting: int
