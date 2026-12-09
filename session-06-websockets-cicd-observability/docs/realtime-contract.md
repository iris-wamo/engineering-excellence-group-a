# Real-time task event contract

## Connection and authorization

Connect to `wss://<api-host>/ws/projects/{project_id}?token=<access-token>`.
The access token is supplied as a query parameter because browser WebSocket
APIs cannot set an `Authorization` header. Query strings can be retained in
browser history, proxy/access logs, and monitoring systems. Use TLS, never log
the token in application code, and configure reverse proxies and monitoring
to redact the `token` query parameter. A token is only accepted if valid at
connection time; an open connection is closed when its `exp` time is reached.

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

## Event envelope (version 1)

Events use the existing `TaskEvent` envelope. UUID values are JSON strings;
`occurred_at` is an RFC 3339 timestamp with a UTC offset. The `data` object
contains event-specific values; unset optional values are serialized as null.

```json
{
  "event_id": "UUID",
  "type": "task.status_changed",
  "version": 1,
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

Supported event names:

| Name | `data` fields |
| --- | --- |
| `task.assigned` | `assignee_id`; optional `from_status` / `to_status` when assignment changes status; optional `comment` |
| `task.status_changed` | `from_status`, `to_status`; optional `comment` |

Comments are not standalone events: an optional note travels in `data.comment`
on the `task.assigned` or `task.status_changed` event that records the action.
There is no `task.commented` event. Event names, field types, timestamp
awareness, and version `1` are enforced by the Pydantic event schema.

Events are relayed through Redis Pub/Sub and are not replayed to new
connections. Clients needing recovery should reconcile through the REST API.

## Errors and close codes

Errors are sent as a JSON message before the socket is closed:

```json
{"error":{"code":"FORBIDDEN","message":"Project membership is required"}}
```

| Close code | Error code | Meaning |
| --- | --- | --- |
| `4400` | `INVALID_MESSAGE` | Missing/invalid subscribe message |
| `4401` | `UNAUTHENTICATED` | Missing, invalid, expired, or unknown-user token |
| `4401` | `TOKEN_EXPIRED` | Access token expired while connected |
| `4403` | `FORBIDDEN` | Not a project member, access revoked, or cross-project subscription |
| `4408` | `ORIGIN_NOT_ALLOWED` | Origin is not in the configured allow-list |
| `1013` | `SERVICE_UNAVAILABLE` | Redis real-time event service is unavailable |

Tokens are never included in error messages or application logs.
Uvicorn access and WebSocket logs redact the `token` query parameter. Reverse
proxies and monitoring systems must be configured to redact it as well.
