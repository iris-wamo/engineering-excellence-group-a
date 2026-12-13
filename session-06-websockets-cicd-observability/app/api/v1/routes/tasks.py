from __future__ import annotations

from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response, status

from app.api.dependencies.deps import (
    PaginationParams,
    RedisDep,
    SessionDep,
    SessionFactoryDep,
)
from app.auth.dependencies import CurrentUserDep, get_current_user
from app.core.exceptions import InvalidStatusTransitionError
from app.models.task import TaskStatus
from app.schemas.task import (
    ActivityLogResponse,
    NotificationResponse,
    TaskAssignmentHistoryResponse,
    TaskAssignRequest,
    TaskAssignResponse,
    TaskCreate,
    TaskListResponse,
    TaskPriorityValue,
    TaskResponse,
    TaskStatusHistoryResponse,
    TaskStatusUpdate,
    TaskStatusValue,
    TaskUpdate,
)
from app.schemas.task_summary import ExternalStatus, SummaryMode, TaskSummaryResponse
from app.services.summary_cache import (
    get_cached_summary,
    invalidate_project_summaries,
    set_cached_summary,
)
from app.services.task_service import (
    TaskService,
    to_activity_log_response,
    to_assignment_history_response,
    to_notification_response,
    to_status_history_response,
    to_task_assign_response,
    to_task_response,
)
from app.services.task_summary_service import (
    ExternalCallConfig,
    TaskSummaryService,
)
from app.workflows.task_status_workflow import InvalidTransitionError

router = APIRouter(
    prefix="/tasks",
    tags=["Tasks"],
    dependencies=[Depends(get_current_user)],
)


def _status_value(status: TaskStatus) -> str:
    """Convert persisted enum values to API status values."""
    return status.value.lower()


def _allowed_status_values(statuses: frozenset[TaskStatus]) -> list[str]:
    """Return API-facing status values in workflow order for stable errors."""
    return [status.value.lower() for status in TaskStatus if status in statuses]


def _transition_error(exc: InvalidTransitionError) -> InvalidStatusTransitionError:
    return InvalidStatusTransitionError(
        current=_status_value(exc.current),
        target=_status_value(exc.target),
        allowed=_allowed_status_values(exc.allowed),
    )


@router.post(
    "",
    response_model=TaskResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new task",
    description=(
        "Creates a task under a project you belong to (404 otherwise). Managers "
        "and admins may assign it to any project member; members can only "
        "create tasks assigned to themselves (403 for another assignee) and "
        "cannot create them as cancelled (403). The assignee must belong to "
        "the project (422)."
    ),
)
async def create_task(
    payload: TaskCreate,
    db: SessionDep,
    redis: RedisDep,
    response: Response,
    current_user: CurrentUserDep,
) -> TaskResponse:
    """POST /tasks - Create a new task."""
    task = await TaskService.create_task(db, payload, actor=current_user)
    await invalidate_project_summaries(redis, db, task.project_id)
    response.headers["location"] = f"/tasks/{task.id}"
    return to_task_response(task)


@router.get(
    "",
    response_model=TaskListResponse,
    status_code=status.HTTP_200_OK,
    summary="List tasks",
    description=(
        "Paginated task list with optional status, priority, project, and "
        "assignee filters. Non-admins only see tasks in their projects."
    ),
)
async def list_tasks(
    db: SessionDep,
    current_user: CurrentUserDep,
    pagination: PaginationParams = Depends(),
    status_filter: TaskStatusValue | None = Query(
        default=None,
        alias="status",
        description="Filter by status: todo | in_progress | in_review | done | cancelled",
    ),
    priority: TaskPriorityValue | None = Query(
        default=None,
        description="Filter by priority: low | medium | high",
    ),
    project_id: UUID | None = Query(default=None, description="Filter by project"),
    assignee_id: UUID | None = Query(default=None, description="Filter by assignee"),
) -> TaskListResponse:
    """GET /tasks - Paginated and filtered task list."""
    tasks, total = await TaskService.get_tasks(
        db,
        current_user,
        page=pagination.page,
        page_size=pagination.page_size,
        status=status_filter,
        priority=priority,
        project_id=project_id,
        assignee_id=assignee_id,
    )
    return TaskListResponse(
        items=[to_task_response(t) for t in tasks],
        page=pagination.page,
        page_size=pagination.page_size,
        total=total,
    )


# must stay above /{task_id}
@router.get(
    "/summary",
    response_model=TaskSummaryResponse,
    status_code=status.HTTP_200_OK,
    summary="Task summary (blocking vs async)",
    description=(
        "Counts by status, overdue count (due_date in the past, not done or "
        "cancelled), tasks assigned to you, plus one simulated external call. "
        "Non-admins only count tasks in their projects. mode=async runs the "
        "work concurrently with asyncio.gather; mode=blocking runs it in "
        "sequence with a blocking time.sleep to show the event loop stalling. "
        "The external call is bounded by asyncio.wait_for: on timeout the "
        'partial summary comes back with external.status="timeout". '
        "The default async result is cached per user in Redis (X-Cache: HIT|MISS)."
    ),
)
async def get_task_summary(
    redis: RedisDep,
    response: Response,
    db: SessionDep,
    session_factory: SessionFactoryDep,
    current_user: CurrentUserDep,
    mode: SummaryMode = Query(default=SummaryMode.ASYNC),
    external_delay: float | None = Query(
        default=None,
        ge=0,
        le=30,
        description="Fake external delay in seconds (above the timeout = timeout)",
    ),
    external_fail: bool | None = Query(
        default=None, description="Force the simulated external call to fail"
    ),
    use_cache: bool = Query(
        default=True, alias="cache", description="Set false to skip the cache"
    ),
) -> TaskSummaryResponse:
    """GET /tasks/summary - Task counts in async or blocking mode."""
    # only the normal request is cached; demo/override requests always compute
    cacheable = (
        use_cache
        and mode is SummaryMode.ASYNC
        and external_delay is None
        and external_fail is None
    )
    if cacheable:
        cached = await get_cached_summary(redis, current_user.id)
        if cached is not None:
            response.headers["X-Cache"] = "HIT"
            return cached

    # release the auth session's connection so the pool isn't exhausted
    await db.close()
    summary = await TaskSummaryService.get_summary(
        session_factory,
        current_user,
        mode=mode,
        external=ExternalCallConfig.from_settings(
            delay=external_delay, fail=external_fail
        ),
    )
    response.headers["X-Cache"] = "MISS"
    # don't keep a partial (timeout/error) summary around for the whole TTL
    if cacheable and summary.external.status is ExternalStatus.OK:
        await set_cached_summary(redis, current_user.id, summary)
    return summary


@router.get(
    "/{task_id}",
    response_model=TaskResponse,
    status_code=status.HTTP_200_OK,
    summary="Get task by ID",
    description=(
        "Fetch a single task by UUID. Returns 404 if missing or outside your projects."
    ),
)
async def get_task(
    task_id: UUID,
    db: SessionDep,
    current_user: CurrentUserDep,
) -> TaskResponse:
    """GET /tasks/{task_id} - Retrieve one task."""
    task = await TaskService.get_task(db, task_id, current_user)
    return to_task_response(task)


@router.patch(
    "/{task_id}",
    response_model=TaskResponse,
    status_code=status.HTTP_200_OK,
    summary="Update task due date",
    description=(
        "Admins and project managers may set or clear due_date (403 for members). "
        "Include a timezone when setting a date; null clears it, and omission "
        "keeps it unchanged. Past dates are allowed on update. Returns 404 for "
        "missing tasks or users outside the project, and 409 if another request "
        "updated the task concurrently. Use /status for status changes."
    ),
)
async def update_task(
    task_id: UUID,
    payload: TaskUpdate,
    db: SessionDep,
    redis: RedisDep,
    current_user: CurrentUserDep,
) -> TaskResponse:
    """PATCH /tasks/{task_id} - Set or clear the due date as an authorized manager."""
    task = await TaskService.update_task(db, task_id, payload, actor=current_user)
    await invalidate_project_summaries(redis, db, task.project_id)
    return to_task_response(task)


@router.patch(
    "/{task_id}/status",
    response_model=TaskResponse,
    status_code=status.HTTP_200_OK,
    summary="Update task status",
    description=(
        "Updates only the task status. Requires a bearer token (401 if missing/invalid). "
        "Members may change status only on tasks assigned to them and cannot cancel; "
        "managers of the project and admins may change any task (403 otherwise). "
        "Transitions must follow todo -> in_progress -> in_review -> done (409 otherwise); "
        "concurrent edits also return 409. Returns 404 if the task does not exist or "
        "is outside your projects."
    ),
)
async def update_task_status(
    task_id: UUID,
    payload: TaskStatusUpdate,
    db: SessionDep,
    redis: RedisDep,
    current_user: CurrentUserDep,
) -> TaskResponse:
    """PATCH /tasks/{task_id}/status - Update task status as the acting user."""
    try:
        task = await TaskService.update_task_status(
            db, task_id, payload, actor=current_user
        )
    except InvalidTransitionError as exc:
        raise _transition_error(exc) from exc
    await invalidate_project_summaries(redis, db, task.project_id)
    return to_task_response(task)


@router.post(
    "/{task_id}/assign",
    response_model=TaskAssignResponse,
    status_code=status.HTTP_200_OK,
    summary="Atomically assign task",
    description=(
        "Executes a 4-step transaction-safe task assignment flow: updates assignee/status, "
        "records assignment history, records status history, and writes an activity log. "
        "If any step fails, the entire transaction rolls back. After the commit, the "
        "assignee notification is queued as a retrying background job "
        "(`notification_queued`); it appears under GET /tasks/{task_id}/notifications. "
        "Managers of the project and admins only; the caller is recorded as the assigner "
        "and the assignee must belong to the project. Concurrent task edits return 409."
    ),
)
async def assign_task(
    task_id: UUID,
    payload: TaskAssignRequest,
    db: SessionDep,
    redis: RedisDep,
    current_user: CurrentUserDep,
    simulate_failure: bool = Query(
        default=False,
        description="Simulate a mid-transaction failure for rollback testing",
    ),
    simulate_failure_step: int = Query(
        default=4,
        ge=1,
        le=4,
        description="Step at which to inject failure (1: task, 2: assign_hist, 3: status_hist, 4: activity)",
    ),
) -> TaskAssignResponse:
    """POST /tasks/{task_id}/assign - Transaction-safe task assignment."""
    try:
        (
            task,
            assignment_history,
            status_history,
            activity_log,
            notification_queued,
        ) = await TaskService.assign_task(
            db,
            task_id,
            payload,
            current_user,
            simulate_failure=simulate_failure,
            simulate_failure_step=simulate_failure_step,
        )
    except InvalidTransitionError as exc:
        raise _transition_error(exc) from exc
    await invalidate_project_summaries(redis, db, task.project_id)
    return to_task_assign_response(
        task,
        assignment_history,
        status_history,
        activity_log,
        notification_queued,
    )


@router.get(
    "/{task_id}/history",
    response_model=dict[
        str, list[TaskAssignmentHistoryResponse] | list[TaskStatusHistoryResponse]
    ],
    status_code=status.HTTP_200_OK,
    summary="Get task assignment and status history",
    description="Fetches audit trail of all assignment and status changes for a task.",
)
async def get_task_history(
    task_id: UUID,
    db: SessionDep,
    current_user: CurrentUserDep,
) -> dict[str, Any]:
    """GET /tasks/{task_id}/history - Task history."""
    assignments, statuses = await TaskService.get_task_history(
        db, task_id, current_user
    )
    return {
        "assignments": [to_assignment_history_response(a) for a in assignments],
        "statuses": [to_status_history_response(s) for s in statuses],
    }


@router.get(
    "/{task_id}/activity",
    response_model=list[ActivityLogResponse],
    status_code=status.HTTP_200_OK,
    summary="Get task activity logs",
    description="Fetches all activity audit logs for a task.",
)
async def get_task_activity(
    task_id: UUID,
    db: SessionDep,
    current_user: CurrentUserDep,
) -> list[ActivityLogResponse]:
    """GET /tasks/{task_id}/activity - Task activity logs."""
    logs = await TaskService.get_task_activity(db, task_id, current_user)
    return [to_activity_log_response(log) for log in logs]


@router.get(
    "/{task_id}/notifications",
    response_model=list[NotificationResponse],
    status_code=status.HTTP_200_OK,
    summary="Get task notifications",
    description="Fetches all notifications generated for a task.",
)
async def get_task_notifications(
    task_id: UUID,
    db: SessionDep,
    current_user: CurrentUserDep,
) -> list[NotificationResponse]:
    """GET /tasks/{task_id}/notifications - Task notifications."""
    notifications = await TaskService.get_task_notifications(db, task_id, current_user)
    return [to_notification_response(n) for n in notifications]
