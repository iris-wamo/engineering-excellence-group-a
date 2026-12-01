# S5-07: Task events with Redis Streams and a consumer group

Issue: [#43](https://github.com/iris-wamo/engineering-excellence-group-a/issues/43)
(Pub/Sub side: [#42](https://github.com/iris-wamo/engineering-excellence-group-a/issues/42), see `pubsub.md`)

## How it works

**Producer.** After a commit, `publish_task_event()` (S5-05) now writes each
event twice:

```
XADD taskflow:stream:task MAXLEN ~ 10000 * event <json>   # durable, for consumer groups
PUBLISH taskflow:events:task <json>                       # fire-and-forget (S5-06)
```

`MAXLEN ~ 10000` keeps roughly the last 10,000 entries so the stream can't grow
forever. The `~` lets Redis trim in whole blocks, which is much cheaper.

**Consumer.** `make stream-consumer` runs `app/events/stream_consumer.py` as a
member of the `notifications` group:

1. **Create the group once.** `XGROUP CREATE taskflow:stream:task notifications 0 MKSTREAM`.
   `MKSTREAM` creates the stream if it doesn't exist yet. If the group already
   exists, Redis replies `BUSYGROUP`, which we ignore, so every start is safe.
2. **Reclaim stuck messages.** `XAUTOCLAIM ... 5000` takes over messages another
   consumer read but didn't ack within 5 seconds.
3. **Read new messages.** `XREADGROUP GROUP notifications <consumer> ... STREAMS taskflow:stream:task >`
   (blocks for up to 2s).
4. **For each message:** check the dedupe key, process it, mark it done with
   `SET ... NX EX 86400`, and **only then** `XACK`.

The consumer name comes from `CONSUMER` (default `hostname-pid`), so every
process is a separate member of the group.

```bash
make run                   # terminal 1: API
make stream-consumer       # terminal 2: consumer (Ctrl+C to stop)
make stream-consumer CRASH=1   # process one message, then exit without XACK
```

## Ack only after processing

`XACK` is the consumer telling Redis "this one is done". Until then, the
message stays in the group's **Pending Entries List (PEL)**, which you can
see with `XPENDING`. If we acked first and then crashed, the message would be
lost. Acking last means a crash leaves it pending, so someone can retry it.
That's **at-least-once** delivery.

## Idempotency (dedupe on `event_id`)

At-least-once means a message can arrive twice, for example when it's reclaimed
after a crash. So the consumer remembers what it has done:

```
key = taskflow:events:processed:notifications:{event_id}
EXISTS key      -> already done: XACK and skip
...process...
SET key <msg id> NX EX 86400
XACK
```

The key is per group, so another group could still process the same event. The
24h TTL stops these keys from piling up. Duplicates are expected within minutes,
not days.

There's one gap: if the consumer crashes **after processing but before the
`SET`**, the event is processed again on retry. That's the normal trade-off of
at-least-once delivery. Real side effects (like emails) should be safe to repeat,
or should be checked against the database.

## Demo 1: consumer stopped → events produced → restart → nothing missed

```
consumer worker-a running
PATCH task eaa7dc7e -> in_progress: 200     <- processed right away
consumer stopped
PATCH task 0b7f5cf2 -> in_progress: 200
PATCH task 649e6b03 -> in_progress: 200
```

While it was stopped, Redis kept the events. `XINFO GROUPS` shows **lag 2** (two
entries the group hasn't read yet):

```
$ redis-cli XLEN taskflow:stream:task
3
$ redis-cli XINFO GROUPS taskflow:stream:task
name notifications   consumers 1   pending 0   last-delivered-id 1795688421973-0   entries-read 1   lag 2
```

After restart, both missed events are processed and acked:

```
INFO consumer worker-a reading taskflow:stream:task as group notifications
INFO 1795688424023-0: processed task.status_changed event_id=3d64a533-... task=0b7f5cf2-... data={'from_status': 'todo', 'to_status': 'in_progress'}
INFO 1795688424023-0: acked
INFO 1795688424039-0: processed task.status_changed event_id=2edfc09e-... task=649e6b03-... data={'from_status': 'todo', 'to_status': 'in_progress'}
INFO 1795688424039-0: acked
```

With Pub/Sub (S5-06), the same two events would be lost.

## Demo 2: crash before ack → XPENDING → XAUTOCLAIM

`worker-a` runs with `CRASH=1`, processes the event and exits before `XACK`:

```
INFO 1795688430098-0: processed task.status_changed event_id=bb0cd2c8-... data={'from_status': 'in_progress', 'to_status': 'in_review'}
ERROR crashed before XACK of 1795688430098-0
```

The message is still pending, owned by the dead `worker-a`:

```
$ redis-cli XPENDING taskflow:stream:task notifications - + 10
1) 1) "1795688430098-0"   # message id
   2) "worker-a"          # owner
   3) (integer) 1511      # idle ms
   4) (integer) 1         # times delivered
```

After 5s, a new consumer `worker-b` starts, reclaims it with `XAUTOCLAIM` and
sees through the dedupe key that the work was already done. It acks without
processing it a second time:

```
INFO consumer worker-b reading taskflow:stream:task as group notifications
INFO 1795688430098-0: reclaimed with XAUTOCLAIM
INFO 1795688430098-0: duplicate event_id=bb0cd2c8-..., acked without processing
```

```
$ redis-cli XPENDING taskflow:stream:task notifications
1) (integer) 0
$ redis-cli TTL taskflow:events:processed:notifications:898ca904-...
(integer) 86384
```

## Pub/Sub vs Streams

| | Pub/Sub (`taskflow:events:task`) | Streams (`taskflow:stream:task`) |
| --- | --- | --- |
| **Durability** | None. Sent to current subscribers, then gone. | Stored in the stream (trimmed at ~10k entries). Persisted to disk with AOF/RDB. |
| **Replay** | No. A restarted subscriber misses everything in between. | Yes. A group resumes from its last delivered id, and you can read any range with `XRANGE`. |
| **Ack** | No. Redis doesn't know if a subscriber handled it. | `XACK`. Unacked messages stay in `XPENDING` and can be reclaimed with `XAUTOCLAIM`. |
| **Fan-out** | Every subscriber gets every message. | Every **group** gets every message. Inside a group, each message goes to **one** consumer, so the work is shared. |
| **Ordering** | Publish order, for each subscriber. | Entries have ordered ids. One consumer reads them in order, but with several consumers or retries, the processing order isn't guaranteed. |
| **Delivery** | At-most-once | At-least-once (so consumers must be idempotent) |
| **Use it for** | Live UI updates, cache hints, things that are fine to lose | Notifications, audit and anything that must be handled |

## Tests

`tests/unit/test_stream_consumer.py` (real Redis, a random stream key per test,
skipped if Redis isn't running):

- creating the group twice is fine (`BUSYGROUP` ignored)
- the publisher writes to the stream with `XADD`
- events added while no consumer runs are all processed later, and nothing is left pending
- crash before ack → 1 pending → another consumer reclaims it with `XAUTOCLAIM` → dedupe skips it → 0 pending
- the same `event_id` sent twice is processed once
- an invalid payload is acked so it isn't redelivered forever

`tests/unit/test_task_events.py` also checks the `XADD` arguments (`maxlen=10000, approximate=True`).
