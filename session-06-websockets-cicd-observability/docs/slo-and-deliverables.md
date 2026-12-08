# Session 3 — DB Transactions & Migrations

> **Changed in Session 5 (S5-09):** the notification is no longer written inside the assignment transaction. The transaction now has 4 steps; after commit, a retrying Celery job writes exactly one notification per assignment. See [s5-09-assignment-notification.md](s5-09-assignment-notification.md).

## Correctness SLO

Task assignment should not create partial writes. If assignment fails, task assignment, assignment history, status history, activity log, and notification record should roll back together.

### Scope & Execution Plan

- **Part A (Schema & Models)**: Define supporting SQLAlchemy models (`TaskAssignmentHistory`, `TaskStatusHistory`, `ActivityLog`, `Notification`), `Project.slug` unique constraint, and relationship mappings. *(Status: Completed)*
- **Part B (Transaction Service & Rollback)**: Implement 5-step atomic task assignment service (`/tasks/{id}/assign`), partial failure rollback handling, unit/integration tests, standalone demo script, and demo documentation. *(Status: Completed)*

### Correctness Verification Targets

- **100% Atomic Commits**: 5-step transaction (task assignee update, assignment history, status history, activity log, and notification) commits atomically on success.
- **Zero Partial Writes Guarantee**: If an exception occurs at any of steps 1 through 5, all staged records are rolled back. 0 orphan records are left in the database.
- **Audit Immutability**: All assignment transitions preserve full lineage (`previous_assignee_id` -> `new_assignee_id`).
- **Database Constraint Defense**: Storage-level uniqueness on `user.email`, `user.username`, and `project.slug`, and foreign key enforcement on all relationships.


## Migration Safety SLO

Database migrations must be safely upgradeable, tested against existing data when applicable, and reversible where rollback is supported.

### Safety Targets

- 100% of migrations must successfully upgrade from their previous revision.
- Migrations modifying existing tables must be tested against existing data.
- `NOT NULL` additions must have an explicit default or backfill strategy.
- Supported downgrade paths must be tested.
- No migration should unintentionally cause data loss.


## Import Debuggability SLO

Raw third-party task import payloads must remain 100% traceable through MongoDB. Failed raw imports should preserve the original JSON payload alongside execution status and detailed error messages for auditability and debugging.

### Debuggability Verification Targets

- **100% Payload Retention**: Every incoming import request is captured in MongoDB collection `raw_task_imports` before relational validation occurs.
- **Traceable Error State**: Validation or database lookup failures record `processed_status = "failed"` along with the exact exception text (`error_message`) without discarding the original payload.
- **Relational Linkage**: Successful imports record `processed_status = "success"` and store the linked PostgreSQL `postgres_task_id` UUID.


## Shared Package Integration SLOs

- Install all six shared helper modules from the exact source revision in `pyproject.toml` and `uv.lock`, without requiring a local package checkout.
- All three list endpoints use the common paginated response and retain 422 responses for invalid pagination values.
- Common error-envelope construction and pagination offset calculations have one shared implementation.
- Requests served through `app.main:application` include `X-Request-ID` on successful and error responses.
- Existing bearer-token protections, role policies, domain workflows, and persistence behavior remain in the application.
- Foundation HTTP compatibility tests run with isolated dependencies and no database connection.

Evidence is maintained in [package notes](shared-package-notes.md), [testing strategy](testing-strategy.md), and the [written demo](../demos/01-shared-package/demo.md).
