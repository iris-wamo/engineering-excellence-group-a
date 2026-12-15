from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import Select, func, select, union
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.roles import UserRole
from app.models.project_member import ProjectMember
from app.models.task import Task, TaskStatus
from app.models.task_assignment_history import TaskAssignmentHistory
from app.models.task_status_history import TaskStatusHistory
from app.models.user import User

_OPEN_EXCLUDED = (TaskStatus.DONE, TaskStatus.CANCELLED)


def _scope(query: Select, member_user_id: UUID | None) -> Select:
    """Only tasks in the user's projects."""
    if member_user_id is None:
        return query
    return query.where(
        Task.project_id.in_(
            select(ProjectMember.project_id).where(
                ProjectMember.user_id == member_user_id
            )
        )
    )


class TaskRepository:
    """Repository handling database operations for Task and task-history entities."""

    @staticmethod
    async def count_by_status(
        db: AsyncSession, *, member_user_id: UUID | None = None
    ) -> dict[TaskStatus, int]:
        """Task count per status."""
        query = _scope(
            select(Task.status, func.count()).group_by(Task.status), member_user_id
        )
        rows = (await db.execute(query)).all()
        return {row[0]: int(row[1]) for row in rows}

    @staticmethod
    async def count_overdue(
        db: AsyncSession, *, now: datetime, member_user_id: UUID | None = None
    ) -> int:
        """Past due and not done/cancelled."""
        query = _scope(
            select(func.count())
            .select_from(Task)
            .where(Task.due_date.is_not(None))
            .where(Task.due_date < now)
            .where(Task.status.not_in(_OPEN_EXCLUDED)),
            member_user_id,
        )
        return int((await db.execute(query)).scalar_one())

    @staticmethod
    async def count_assigned_to(
        db: AsyncSession, user_id: UUID, *, member_user_id: UUID | None = None
    ) -> int:
        """Tasks assigned to the user."""
        query = _scope(
            select(func.count()).select_from(Task).where(Task.assigned_to == user_id),
            member_user_id,
        )
        return int((await db.execute(query)).scalar_one())

    @staticmethod
    async def summary_audience(db: AsyncSession, project_id: UUID) -> set[UUID]:
        """Project members plus admins: everyone whose summary counts this project."""
        query = union(
            select(ProjectMember.user_id).where(ProjectMember.project_id == project_id),
            select(User.id).where(User.role == UserRole.ADMIN),
        )
        return set((await db.execute(query)).scalars().all())

    @staticmethod
    async def get_by_id(db: AsyncSession, task_id: UUID) -> Task | None:
        """Fetch task by UUID primary key."""
        result = await db.execute(select(Task).where(Task.id == task_id))
        return result.scalar_one_or_none()

    @staticmethod
    async def get_all(
        db: AsyncSession,
        *,
        limit: int = 10,
        offset: int = 0,
        member_user_id: UUID | None = None,
        **filters,
    ) -> tuple[list[Task], int]:
        """Fetch paginated list of tasks with optional dynamic filters.

        ``member_user_id`` limits the result to tasks in projects that user
        belongs to.
        """
        query = select(Task)

        if member_user_id is not None:
            query = query.where(
                Task.project_id.in_(
                    select(ProjectMember.project_id).where(
                        ProjectMember.user_id == member_user_id
                    )
                )
            )

        for key, value in filters.items():
            if value is not None and hasattr(Task, key):
                query = query.where(getattr(Task, key) == value)

        count_query = select(func.count()).select_from(query.subquery())
        total = (await db.execute(count_query)).scalar_one()

        result = await db.execute(query.order_by(Task.id).offset(offset).limit(limit))
        tasks = list(result.scalars().all())
        return tasks, total

    @staticmethod
    async def create(db: AsyncSession, **kwargs) -> Task:
        """Create and persist a new task entity in the database."""
        task = Task(**kwargs)
        db.add(task)
        await db.commit()
        await db.refresh(task)
        return task

    @staticmethod
    async def update(db: AsyncSession, task: Task, **kwargs) -> Task:
        """Update any attributes on an existing task entity dynamically."""
        for key, value in kwargs.items():
            if hasattr(task, key):
                setattr(task, key, value)
        await db.commit()
        await db.refresh(task)
        return task

    @staticmethod
    async def update_status(
        db: AsyncSession,
        task: Task,
        status: TaskStatus,
    ) -> Task:
        """Update status on an existing task (wraps generic update)."""
        return await TaskRepository.update(db, task, status=status)

    @staticmethod
    def stage_update_status(
        db: AsyncSession,
        task: Task,
        status: TaskStatus,
    ) -> None:
        """Stage status update on an existing task without committing."""
        task.status = status
        db.add(task)

    # ------------------------------------------------------------------
    # Write operations for transaction-safe assignment (staged, no commit)
    # ------------------------------------------------------------------

    @staticmethod
    def stage_task_assignment(
        db: AsyncSession,
        task: Task,
        *,
        assignee_id: UUID,
        assigned_by_id: UUID,
        new_status: TaskStatus | None,
        now: datetime,
    ) -> None:
        """Stage task assignee/status update in the current session (no commit)."""
        task.assigned_to = assignee_id
        task.assigned_by = assigned_by_id
        if new_status is not None and new_status != task.status:
            task.status = new_status
        task.updated_at = now
        db.add(task)

    @staticmethod
    def add_assignment_history(
        db: AsyncSession,
        *,
        task_id: UUID,
        previous_assignee_id: UUID | None,
        new_assignee_id: UUID,
        assigned_by_id: UUID,
        created_at: datetime,
    ) -> TaskAssignmentHistory:
        """Stage a new TaskAssignmentHistory record (no commit)."""
        record = TaskAssignmentHistory(
            task_id=task_id,
            previous_assignee_id=previous_assignee_id,
            new_assignee_id=new_assignee_id,
            assigned_by_id=assigned_by_id,
            created_at=created_at,
        )
        db.add(record)
        return record

    @staticmethod
    def add_status_history(
        db: AsyncSession,
        *,
        task_id: UUID,
        previous_status: TaskStatus,
        new_status: TaskStatus,
        changed_by_id: UUID,
        created_at: datetime,
    ) -> TaskStatusHistory:
        """Stage a new TaskStatusHistory record (no commit)."""
        record = TaskStatusHistory(
            task_id=task_id,
            previous_status=previous_status,
            new_status=new_status,
            changed_by_id=changed_by_id,
            created_at=created_at,
        )
        db.add(record)
        return record

    # ------------------------------------------------------------------
    # Read operations for assignment audit trail
    # ------------------------------------------------------------------

    @staticmethod
    async def get_assignment_history(
        db: AsyncSession, task_id: UUID
    ) -> list[TaskAssignmentHistory]:
        """Fetch all assignment history entries for a given task, ordered chronologically."""
        stmt = (
            select(TaskAssignmentHistory)
            .where(TaskAssignmentHistory.task_id == task_id)
            .order_by(TaskAssignmentHistory.created_at.desc())
        )
        result = await db.execute(stmt)
        return list(result.scalars().all())

    @staticmethod
    async def get_assignment_history_by_id(
        db: AsyncSession, history_id: UUID
    ) -> TaskAssignmentHistory | None:
        """Fetch one assignment history entry by primary key."""
        return await db.get(TaskAssignmentHistory, history_id)

    @staticmethod
    async def get_status_history(
        db: AsyncSession, task_id: UUID
    ) -> list[TaskStatusHistory]:
        """Fetch all status history entries for a given task, ordered chronologically."""
        stmt = (
            select(TaskStatusHistory)
            .where(TaskStatusHistory.task_id == task_id)
            .order_by(TaskStatusHistory.created_at.desc())
        )
        result = await db.execute(stmt)
        return list(result.scalars().all())
