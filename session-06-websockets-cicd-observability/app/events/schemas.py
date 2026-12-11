"""Versioned task domain events."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal
from uuid import UUID, uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

TASK_EVENT_VERSION: Literal[1] = 1


class TaskEventType(StrEnum):
    ASSIGNED = "task.assigned"
    STATUS_CHANGED = "task.status_changed"


class TaskEventData(BaseModel):
    model_config = ConfigDict(extra="forbid")

    from_status: str | None = None
    to_status: str | None = None
    assignee_id: UUID | None = None
    comment: str | None = Field(default=None, max_length=500)


class TaskEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: UUID = Field(default_factory=uuid4)
    type: TaskEventType
    version: Literal[1] = TASK_EVENT_VERSION
    task_revision: int | None = Field(default=None, ge=1)
    occurred_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))
    actor_id: UUID
    task_id: UUID
    project_id: UUID
    data: TaskEventData = Field(default_factory=TaskEventData)
