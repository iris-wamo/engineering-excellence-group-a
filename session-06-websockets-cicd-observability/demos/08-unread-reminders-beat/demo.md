# Demo 08: Unread reminders with Celery Beat and an overlap lock (S5-10)

The design and the reasoning behind it are in
[`docs/s5-10-unread-reminders.md`](../../docs/s5-10-unread-reminders.md). Everything
below was run locally, and the output is in [`evidence/`](evidence/).

## Setup (demo timings)

```bash
export UNREAD_REMINDER_INTERVAL_SECONDS=60 UNREAD_REMINDER_THRESHOLD_SECONDS=120 \
       UNREAD_REMINDER_WINDOW_SECONDS=300 UNREAD_REMINDER_LOCK_TTL_SECONDS=90
make migrate
make demo-reminders STEP=seed     # 3 eligible users, 1 all-read, 1 too recent
make celery-worker                # terminal 1 (same exports)
make celery-beat                  # terminal 2 (same exports), exactly one
make demo-reminders STEP=status   # any time: unread counts, reminders per window, lock
```

## 1. Beat tick → worker sends reminders

`evidence/01-first-tick.txt`:

```
Scheduler: Sending due task send-unread-reminders (taskflow.send_unread_reminders)
run_id=a36631a9 event=started key=taskflow:lock:unread_reminders ttl=90s
run_id=a36631a9 event=completed candidates=41 sent=41 duplicates=0 failed=0 …
Eligible1..3  reminders=1   AllRead reminders=0   TooRecent reminders=0   lock: free
```

The 41 users are the 3 seeded ones plus dev-database users with unread S5-09
notifications. `TooRecent` was reminded in a later window, once its notification
passed the 120 s threshold.

## 2. Reruns don't spam: one reminder per user per window

`evidence/02-one-reminder-per-window-many-ticks.txt` covers about 16 hours of ticks.
The first run in each new 5-minute window sends 42; every other run in the same
window logs `candidates=0 sent=0`. In `evidence/06-next-window-and-status.txt`, every
user's reminder windows are all distinct.

## 3. Overlap lock: a tick while another run holds the lock

```bash
make demo-reminders STEP=hold-lock    # holds taskflow:lock:unread_reminders for 75s
```

`evidence/03-lock-held-tick-skipped.txt`:

```
13:40:04 Scheduler: Sending due task send-unread-reminders
run_id=7bc00f02 event=skipped reason=lock_held key=taskflow:lock:unread_reminders
lock TTL remaining: 20
(next tick, after the TTL freed the lock) run_id=d4448e16 event=completed sent=42
```

## 4. Truly overlapping runs

```bash
make demo-reminders STEP=trigger      # COUNT=3 runs enqueued at the same instant
```

`evidence/04-overlapping-runs.txt` (2 worker processes):

```
13:41:13,577 SpawnPoolWorker-2 run 0403e2ee event=started
13:41:13,586 SpawnPoolWorker-1 run cede80d5 event=skipped reason=lock_held   ← overlapped
13:41:13,605 SpawnPoolWorker-2 run 0403e2ee event=completed sent=0
13:41:13,613 SpawnPoolWorker-2 run 4645057d event=started → completed sent=0 ← same window
```

## 5. Why only one Beat

`evidence/05-two-beats.txt`: with a second Beat started, every minute had two sends
(:04 from Beat 1 and :23 from Beat 2) and two runs. Both runs sent 0 because of the
window constraint, but the work doubled. Run exactly one Beat.

## 6. Database consistency after everything

`evidence/07-db-consistency.txt`:

```
reminder_rows | reminder_notifications | orphan_notifications | duplicate_windows
          923 |                    923 |                    0 |                 0
```

## 7. Index usage

```bash
make demo-reminders STEP=bulk         # +50,000 notifications, 90% read
make demo-reminders STEP=explain
```

`evidence/08-explain-index.txt` shows a bitmap index scan on
`ix_notification_unread_recipient_created` (9,415 of 54,469 rows, because only
unread rows are indexed), an anti-join on the reminder table, and **2.9 ms** total.
The bulk rows were deleted afterwards.

## 8. Compose

`docker compose up -d --build celery-beat` gives `celery-beat-1 | beat: Starting...`
(`evidence/09-compose-celery-beat.txt`).

## 9. Tests

```bash
make quality     # 362 passed; ruff, format, mypy clean
```
