# Postmortem: "Can't locate revision" after testing an unmerged migration

**Date:** December 2026 (during Session 6 review work)
**Impact:** local development only. The API and the test suite would not start
on `dev` for one developer until the database was repaired by hand. No shared,
staging or production data was involved.
**Status:** resolved; prevention partly automated (see Actions).

## Summary

While reviewing PR #77 (client state recovery), the reviewer ran that branch's
migrations against their normal local databases (`taskflow` and
`taskflow_test`). PR #77 adds revision `a9c5e1d7f203`, which creates a
`task.revision` column. After switching back to `dev`, which does not contain
that migration file, every Alembic command failed:

```
alembic.util.exc.CommandError: Can't locate revision identified by 'a9c5e1d7f203'
```

The database said it was at a revision the code had never heard of, so Alembic
could neither upgrade nor downgrade it, and tests that run `alembic upgrade
head` stopped at setup.

## Timeline

1. Checked out `feature/S6-06-client-state-recovery` to review PR #77.
2. Ran the branch's tests, which ran `alembic upgrade head` against the shared
   local databases: `alembic_version` became `a9c5e1d7f203` and the
   `task.revision` column was added.
3. Switched back to `dev` and ran the test suite: setup failed with "Can't
   locate revision".
4. Diagnosed: `SELECT version_num FROM alembic_version` showed the PR's
   revision; `ls alembic/versions` on `dev` did not have it.
5. Repaired both databases by hand: dropped `task.revision` and set
   `alembic_version` back to `f2a7c4d81e35` (the head on `dev`).
6. Re-ran `alembic upgrade head` and the full suite on `dev`: green.

A second, smaller case of the same problem happened when locally built test
images (with an extra migration) were deployed to the staging simulation:
the staging database ended up ahead of the real images. It was fixed by
recreating the staging volume (`docker compose -p taskflow-staging down -v`).

## Root cause

**One database shared by every branch.** Alembic stores a single "current
revision" in the database. A migration that exists only on a feature branch
moves the database to a state that other branches cannot describe. Git makes
switching branches instant; the database does not switch with it.

Contributing factors:

- The PR's migration was run with `upgrade head` but never downgraded before
  leaving the branch, while the branch's code (which has the downgrade) was
  still checked out.
- Nothing warned that the database was ahead of the code until a command failed.

## What went well

- Every migration in the repo has a working `downgrade()`, so the fix was
  mechanical once the cause was clear.
- The failure was loud (Alembic refused to run) rather than silent: no code
  ran against a schema it did not expect.

## Actions

| Action | Status |
| --- | --- |
| CI test: the migration graph has exactly one head, and every migration defines `downgrade()` (`tests/unit/test_migration_heads.py`) | Done (S6-03) |
| CI runs `alembic check`: models and migrations must match | Done (S6-03) |
| Releases never migrate on rollback; migrations must be backward compatible (expand/contract), see `docs/release.md` | Done (S6-03) |
| Review rule: before leaving a branch that adds a migration, run `uv run alembic downgrade -1` (once per migration it added) while still on that branch | Team practice |
| To test someone else's migration, use a throwaway database: `createdb taskflow_pr77` and point `POSTGRES_DB` / `TEST_DATABASE_URL` at it, then drop it | Team practice |

## How to recover if it happens again

On the branch that **has** the migration file (preferred):

```bash
git switch <feature-branch>
uv run alembic downgrade <revision-on-dev>   # e.g. f2a7c4d81e35
git switch dev
```

If that branch is gone, undo the migration's changes by hand (read its
`downgrade()` in the PR diff), then:

```sql
UPDATE alembic_version SET version_num = '<revision-on-dev>';
```

For a local database with no data worth keeping, dropping and recreating it
and running `alembic upgrade head` is simplest.
