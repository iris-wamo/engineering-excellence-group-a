"""Redis distributed lock for scheduled jobs (S5-10).

``SET taskflow:lock:<name> <token> NX EX <ttl>`` acquires the lock only if
nobody holds it, and the TTL frees it if the holder crashes. Each holder gets
a random token, and release runs a Lua compare-and-delete, so a run can never
delete a lock that has since expired and been taken by another run.

Synchronous on purpose: Celery tasks are synchronous. Reuse it for any job
that must not overlap with itself::

    with RedisLock(client, "nightly_cleanup", ttl_seconds=600) as lock:
        if not lock.acquired:
            return  # another run is active
        ...
"""

from __future__ import annotations

import logging
import secrets
from types import TracebackType

from redis import Redis
from redis.exceptions import RedisError

logger = logging.getLogger("taskflow.locks")

LOCK_KEY_PREFIX = "taskflow:lock:"

# Delete the key only if it still holds our token. GET + DEL in one script
# is atomic in Redis; two separate commands would race with expiry.
_RELEASE_SCRIPT = """
if redis.call("GET", KEYS[1]) == ARGV[1] then
    return redis.call("DEL", KEYS[1])
end
return 0
"""


def lock_key(name: str) -> str:
    return f"{LOCK_KEY_PREFIX}{name}"


class RedisLock:
    """A non-blocking, expiring lock owned by a random token."""

    def __init__(self, client: Redis, name: str, ttl_seconds: int) -> None:
        if ttl_seconds < 1:
            raise ValueError("ttl_seconds must be >= 1")
        self.client = client
        self.name = name
        self.key = lock_key(name)
        self.ttl_seconds = ttl_seconds
        self.token: str | None = None
        self._release = client.register_script(_RELEASE_SCRIPT)

    @property
    def acquired(self) -> bool:
        return self.token is not None

    def acquire(self) -> bool:
        """Try once. True if we now hold the lock. Redis errors propagate."""
        token = secrets.token_hex(16)
        if self.client.set(self.key, token, nx=True, ex=self.ttl_seconds):
            self.token = token
            return True
        return False

    def release(self) -> bool:
        """Release only if we still own it. Never raises.

        Returns False if we didn't hold it, it had already expired (and maybe
        been re-acquired by someone else), or Redis is unreachable; in the
        last case the TTL frees it.
        """
        if self.token is None:
            return False
        token, self.token = self.token, None
        try:
            return bool(self._release(keys=[self.key], args=[token]))
        except RedisError as exc:
            logger.warning(
                "lock release failed key=%s error=%r (expires in <= %ss)",
                self.key,
                exc,
                self.ttl_seconds,
            )
            return False

    def __enter__(self) -> RedisLock:
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.release()
