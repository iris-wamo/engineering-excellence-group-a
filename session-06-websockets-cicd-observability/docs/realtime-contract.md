# Real-time task event contract

## Connection and authorization

Connect to `wss://<api-host>/ws/projects/{project_id}?token=<access-token>`.
The access token is supplied as a query parameter because browser WebSocket
APIs cannot set an `Authorization` header. Query strings can be retained in
browser history, proxy/access logs, and monitoring systems. Use TLS, never log
the token in application code, and configure reverse proxies and monitoring
to redact the `token` query parameter. The API redacts this parameter from
Uvicorn logs. A token is only accepted if valid at connection time; an open
connection is closed when its `exp` time is reached.

The `Origin` header must exactly match one of the comma-separated origins in
`WEBSOCKET_ALLOWED_ORIGINS`. An unset/empty allow-list rejects every origin.
After connecting, send a JSON subscription:

```json
{"type":"subscribe","project_id":"<same project UUID as the URL>"}
```

The server checks project access during connection and reloads the user's
current role and project access for every subscription. Subscribing to any
project other than the URL project is forbidden. A successful subscription
receives:

```json
{"type":"subscribed","project_id":"<project UUID>"}
```

The server uses WebSocket protocol ping frames every 20 seconds and closes
connections that fail to answer within 20 seconds. Browser WebSocket clients
answer protocol pings automatically. Client messages are limited to 65,536
bytes and 60 messages per 10-second window per connection.

## Event envelope (version 1)

Events use the existing `TaskEvent` envelope. UUID values are JSON strings;
`occurred_at` is an RFC 3339 timestamp with a UTC offset. The `data` object
contains event-specific values; unset optional values are serialized as null.

```json
{
  "event_id": "UUID",
  "type": "task.status_changed",
  "version": 1,
  "task_revision": 8,
  "occurred_at": "2026-12-09T00:00:00Z",
  "actor_id": "UUID",
  "task_id": "UUID",
  "project_id": "UUID",
  "data": {
    "from_status": "todo",
    "to_status": "in_progress",
    "assignee_id": null,
    "comment": "Starting this now"
  }
}
```

`version` is the event-envelope schema version; it is not the task's revision.
`task_revision` is the persisted task resource revision and increases on each
ORM update. The REST `TaskResponse.revision` contains the same value. Current
publishers set `task_revision` and `occurred_at` immediately after the database
commit. Legacy events without a task revision must trigger a REST reconciliation
instead of being applied as a current resource update.

Supported event names:

| Name | `data` fields |
| --- | --- |
| `task.assigned` | `assignee_id`; optional `from_status` / `to_status` when assignment changes status; optional `comment` |
| `task.status_changed` | `from_status`, `to_status`; optional `comment` |

Comments are not standalone events: an optional note travels in `data.comment`
on the `task.assigned` or `task.status_changed` event that records the action.
There is no `task.commented` event. Event names, field types, timestamp awareness, and schema version `1` are
enforced by the Pydantic event schema.

Events are relayed through Redis Pub/Sub and are not replayed to new
connections. Clients needing recovery should reconcile through the REST API.
Each API process runs one Redis subscriber and sends received events only to
that process's subscribed sockets for the event's project. Local in-memory
broadcast alone cannot reach sockets connected to other API processes.

Each socket has a bounded outbound queue of 32 messages. If a client cannot
keep up and the queue fills, that socket is closed with `1013`; queued messages
are discarded and counted rather than blocking delivery to other clients.

## Errors and close codes

Errors are sent as JSON messages:

```json
{"error":{"code":"FORBIDDEN","message":"Project membership is required"}}
```

| Close code | Error code | Meaning |
| --- | --- | --- |
| `4401` | `UNAUTHENTICATED` | Missing, invalid, expired, or unknown-user token |
| `4401` | `TOKEN_EXPIRED` | Access token expired while connected |
| `4403` | `FORBIDDEN` | Not a project member, access revoked, or cross-project subscription |
| `4408` | `ORIGIN_NOT_ALLOWED` | Origin is not in the configured allow-list |
| `4429` | `RATE_LIMITED` | Per-connection message limit exceeded |
| `1009` | `MESSAGE_TOO_LARGE` | Message exceeds 65,536 bytes |
| `1013` | `SERVICE_UNAVAILABLE` | Redis real-time event service is unavailable |
| `1013` | `SLOW_CLIENT` close reason | Outbound queue filled; client could not keep up |

Malformed JSON and unknown message types receive an `INVALID_MESSAGE` error
event; the socket remains open so the client can recover. Invalid subscribe
payloads are handled the same way. Cross-project subscriptions and access
revocation close the socket with `4403`.

The API records `ws_connections`, `ws_messages_sent_total`, and
`ws_messages_dropped_total` Prometheus metrics without user, task, or project
labels. The S6-07 metrics endpoint exposes these process-local instruments.
Structured connection logs include event, connection and project identifiers,
but never tokens. Uvicorn access and WebSocket logs redact the `token` query
parameter. Reverse proxies and monitoring systems must be configured to redact
it as well.

## Two-instance fan-out demo

Start the Compose stack and seed its local RBAC demo:

```bash
docker compose up --build -d
make seed-rbac
```

The stack starts `api` on port `8000` and `api-2` on port `8001`. Both
instances use the same Redis Pub/Sub channel and database. Open two WebSocket
clients, one to each API URL, using an authorized demo user's token. Subscribe
both clients to the same project, then change an authorized task's status
through either API. Both sockets should receive the resulting event, although
neither API process has the other process's sockets in memory. This
demonstrates why a local connection manager alone is insufficient for multiple
API workers.

The Redis-backed cross-instance test runs with the normal integration suite:
`uv run pytest tests/integration/test_websocket_multi_instance.py`.

The task event publisher writes to Redis only after the database transaction
commits; a failed commit therefore produces no WebSocket event.
