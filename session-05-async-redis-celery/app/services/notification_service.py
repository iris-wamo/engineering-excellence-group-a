"""Assignment notification delivery, run by the Celery job (S5-09).

This module knows nothing about Celery. It loads the assignment, writes at most
one notification for it, and classifies failures:

* ``PermanentNotificationError``: retrying cannot help (the assignment, task or
  a user is gone, or the job arguments are invalid). The job logs and finishes.
* Anything else propagates. The Celery task decides which of those are
  transient (DB connection drops, timeouts) and retries them.
"""

from __future__ import annotations

import enum
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories.notification_repository import NotificationRepository
from app.repositories.task_repository import TaskRepository
from app.repositories.user_repository import UserRepository

ASSIGNMENT_NOTIFICATION_TYPE = "task_assignment"


class PermanentNotificationError(Exception):
    """The notification can never be delivered; do not retry."""


class TransientNotificationError(Exception):
    """A temporary failure; the job should retry."""


class DeliveryOutcome(enum.StrEnum):
    CREATED = "created"
    DUPLICATE = "duplicate"


@dataclass(frozen=True)
class DeliveryResult:
    outcome: DeliveryOutcome
    notification_id: UUID | None


def assignment_message(task_title: str, assigner_name: str) -> str:
    return f"You have been assigned to task '{task_title}' by {assigner_name}."


async def deliver_assignment_notification(
    session_factory: Callable[[], Any],
    assignment_history_id: UUID,
) -> DeliveryResult:
    """Write the notification for one assignment exactly once.

    Deleting a task or user cascades to its assignment-history rows, so a
    missing history row covers "task deleted" and "user deleted". The other
    lookups catch rows removed between the API commit and this job.
    """
    session: AsyncSession
    async with session_factory() as session:
        history = await TaskRepository.get_assignment_history_by_id(
            session, assignment_history_id
        )
        if history is None:
            raise PermanentNotificationError(
                f"assignment history {assignment_history_id} not found "
                "(task or user deleted)"
            )
        task = await TaskRepository.get_by_id(session, history.task_id)
        if task is None:
            raise PermanentNotificationError(f"task {history.task_id} not found")
        assignee = await UserRepository.get_by_id(session, history.new_assignee_id)
        if assignee is None:
            raise PermanentNotificationError(
                f"assignee {history.new_assignee_id} not found"
            )
        assigner = await UserRepository.get_by_id(session, history.assigned_by_id)
        if assigner is None:
            raise PermanentNotificationError(
                f"assigner {history.assigned_by_id} not found"
            )

        try:
            notification_id = (
                await NotificationRepository.insert_for_assignment_if_absent(
                    session,
                    assignment_history_id=history.id,
                    recipient_id=history.new_assignee_id,
                    task_id=history.task_id,
                    type=ASSIGNMENT_NOTIFICATION_TYPE,
                    message=assignment_message(task.title, assigner.name),
                )
            )
            await session.commit()
        except IntegrityError as exc:
            # Unique conflicts are absorbed by ON CONFLICT, so this is an FK
            # violation: a referenced row was deleted after the lookups above.
            await session.rollback()
            raise PermanentNotificationError(
                f"referenced row deleted during delivery: {exc.orig!r}"
            ) from exc

    if notification_id is None:
        return DeliveryResult(DeliveryOutcome.DUPLICATE, None)
    return DeliveryResult(DeliveryOutcome.CREATED, notification_id)
