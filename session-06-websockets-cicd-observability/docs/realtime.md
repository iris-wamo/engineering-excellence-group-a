# Real-time delivery, recovery, and operations

## Run the two-user demo

Start the local stack and seed its demo users:

```bash
docker compose up --build -d
make seed-rbac
```

Configure `WEBSOCKET_ALLOWED_ORIGINS` to include the origin entered by the
client, then run:

```bash
uv run python -m scripts.realtime_demo
```

Enter the API base URL, a project UUID, the allowed Origin, and credentials for
two distinct users who belong to that project. Passwords are read without
echoing. Each user gets an independent WebSocket connection. The client prints
the current REST task counts, then prints authorized events as they arrive.
Use a project containing tasks assigned to the demo users to exercise status
updates.

The client reconnects with capped exponential backoff and jitter. Every
successful subscription fetches all pages of `GET /tasks?project_id=...`.
Events received during that snapshot are buffered and reconciled with it.
`event_id` values are deduplicated; task deltas are applied only when their
`task_revision` is the next revision. Duplicate, stale, legacy, or gapped
events trigger or defer to REST reconciliation rather than overwriting newer
state. Changing projects or logging out clears the prior project state.

## Source of truth and delivery semantics

The database, exposed through the authorized REST API, is authoritative. A
WebSocket event is a low-latency notification, not a durable record or a
replacement for an HTTP response. The event's `occurred_at` is set after the
database commit; `task_revision` is the persisted task revision. The envelope
`version` is only the schema version. See [realtime-contract.md](realtime-contract.md)
for the wire format and close codes.

The API currently writes each committed event to a bounded Redis Stream and
publishes it to Redis Pub/Sub. WebSocket fan-out consumes Pub/Sub only:

- Pub/Sub is transient. Disconnected API instances and clients do not receive
  replay; messages published during an outage can be lost to WebSocket
  consumers.
- The Stream retains up to 10,000 events, but no WebSocket consumer group or
  replay cursor is implemented. Its presence does not make socket delivery
  durable.
- Since #84 a transactional outbox records each event in the same transaction
  as the change and the relay retries publication, so an event is no longer
  lost when Redis is down at commit time ([outbox.md](outbox.md)). Delivery to
  *connected sockets* is still Pub/Sub: a client offline during the publish
  does not get it replayed. Redis Streams with consumer groups and persisted
  per-client cursors would be needed for that, and are not implemented.

There is no global ordering guarantee across tasks or API instances. Task
revisions provide per-task ordering; clients accept only the next revision and
use `event_id` for duplicate suppression. `occurred_at` is useful for
measurement, not a global ordering key. Redis Pub/Sub does not replay missed
messages, so a client reconciles through REST after reconnecting and whenever
it detects a revision gap. Clients must tolerate duplicates, gaps, and lost
notifications.

Each API process keeps its own WebSocket connections and runs a Redis
subscriber that relays only to its local sockets for the event's project.
Redis allows an event published through one API instance to reach sockets on
another instance while both are connected. It does not share connection state
or provide replay. Queue bounds and slow-client closes are described in the
contract.

## Choosing a client transport

- **WebSockets** provide a persistent, bidirectional channel and suit clients
  that need low-latency notifications or interactive messages. They require
  connection lifecycle, heartbeat, backpressure, authentication, and
  reconnect/recovery handling.
- **Server-Sent Events (SSE)** provide a simpler one-way server-to-browser
  stream over HTTP and can use HTTP authentication more naturally. They still
  need reconnect handling and an event ID/replay source for reliable recovery.
- **Polling** is simplest and works through ordinary HTTP infrastructure, but
  adds request overhead and latency proportional to the polling interval.

The current TaskFlow client uses WebSockets for notification and the existing
REST API for authoritative state and recovery.

## Failure experiments

Experiments used an isolated local stack (`s6-06-realtime-test`), two local
Uvicorn processes on ports 18000 and 18001, and two distinct project members.
The existing Compose stack was not stopped or modified.

### API instance restart

Both demo users were connected to API instance 18000. That process was stopped;
while it was unavailable, a status transition was committed through instance
18001 (task revision 1 to 2). The unavailable instance could not fan out the
notification, and Pub/Sub provided no replay. After instance 18000 restarted,
both clients reconnected and recovered through the REST task list. The
recovered snapshot contained 55 tasks with `in_progress=52` and `todo=3`,
including the transition committed during the restart.

### Redis interruption

With both demo clients connected, Redis was stopped briefly. A status
transition (revision 1 to 2) committed to PostgreSQL, but the event publisher
logged a Redis connection error and did not publish the event; connected
clients received no notification during the interruption. The database update
was not rolled back.

After Redis restarted, both API subscribers reconnected. A subsequent
transition of that same task (revision 2 to 3) was published. Both clients
detected the revision gap, fetched REST state, and recovered to `in_review`.
Their resulting snapshot had 55 tasks with `in_progress=52`, `in_review=1`,
and `todo=2`. The missing revision-2 notification was not replayed; its
committed state was recovered from the database-backed REST response.

## Measurements

The notification-latency harness is `scripts/measure_realtime.py`. It creates
the requested number of tasks, then makes sequential status updates while two
different users listen on separate API instances. It reports latency from the
event's post-commit `occurred_at` timestamp to client arrival.

Observed local run:

| Metric | Result |
| --- | --- |
| Target p95 notification latency | <= 1 second |
| Workload | 50 sequential committed status updates |
| WebSocket clients | 2 distinct users, one connected to each of 2 API instances |
| Event arrivals | 100 (50 per client) |
| Update-and-delivery duration | 1.176 seconds |
| Observed p95 commit-to-client latency | 10.05 ms |

This is a small local functional measurement, not a production capacity or
latency guarantee. It uses local API, database, Redis, and client clocks and
does not model production network distance or contention.

Run the harness only against a disposable test project: it creates tasks and
changes their status.

```bash
uv run python -m scripts.measure_realtime \
  --api-a http://127.0.0.1:18000 \
  --api-b http://127.0.0.1:18001 \
  --project-id <project-uuid> \
  --origin http://localhost:18080 \
  --count 50
```

### Authorization rejection checks

The WebSocket authorization tests cover eight negative cases: missing token,
invalid token, expired token at handshake, non-member, disallowed Origin,
cross-project subscription, membership revoked before subscription, and token
expiry while connected. All 8 of 8 were rejected as expected (100% for this
test matrix). This is test coverage, not an observed production rejection
rate. The tests run in CI with:

```bash
uv run pytest tests/auth/test_websocket_auth.py
```

## Security

Production deployments must use `wss://` and TLS. The server checks the
configured Origin allow-list at handshake; it also checks project membership
at connection and re-checks authorization for every subscription. An
authorized client must not subscribe to a different project.

The browser WebSocket API cannot set an `Authorization` header, so this
endpoint transports the access token in the URL query string. Query strings
may be retained by proxies, access logs, browser tooling, or monitoring.
Uvicorn access logs redact `token`; deployments must also redact it in
reverse-proxy and observability logs. Never print or persist tokens in the
client. The server closes a socket when its token expires; the demo stops on
authentication rejection and requires the user to log in again.
