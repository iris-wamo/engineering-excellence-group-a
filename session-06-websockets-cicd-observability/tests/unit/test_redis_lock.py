"""S5-10: the reusable Redis lock (SET NX EX + token-checked Lua release).

Runs against the real Redis from settings (skipped if it isn't running). Each
test uses its own lock name, so a dev worker/beat is never disturbed.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator

import pytest
from redis import Redis
from redis.exceptions import RedisError

from app.core.config import settings
from app.core.locks import LOCK_KEY_PREFIX, RedisLock, lock_key


@pytest.fixture
def client() -> Iterator[Redis]:
    c = Redis.from_url(settings.REDIS_URL, decode_responses=True)
    try:
        c.ping()
    except (RedisError, OSError):
        pytest.skip("Redis is not running")
    yield c
    c.close()


@pytest.fixture
def name(client: Redis) -> Iterator[str]:
    lock_name = f"test:{uuid.uuid4().hex}"
    yield lock_name
    client.delete(lock_key(lock_name))


def test_key_format() -> None:
    assert lock_key("unread_reminders") == "taskflow:lock:unread_reminders"
    assert LOCK_KEY_PREFIX == "taskflow:lock:"


def test_acquire_sets_token_with_ttl(client: Redis, name: str) -> None:
    lock = RedisLock(client, name, ttl_seconds=30)

    assert lock.acquire() is True
    assert lock.acquired
    assert client.get(lock.key) == lock.token
    assert 0 < client.ttl(lock.key) <= 30


def test_second_holder_is_refused_while_held(client: Redis, name: str) -> None:
    first = RedisLock(client, name, ttl_seconds=30)
    second = RedisLock(client, name, ttl_seconds=30)

    assert first.acquire() is True
    assert second.acquire() is False
    assert not second.acquired
    assert client.get(first.key) == first.token


def test_tokens_are_unique_per_holder(client: Redis, name: str) -> None:
    tokens = set()
    for _ in range(5):
        lock = RedisLock(client, name, ttl_seconds=30)
        assert lock.acquire()
        tokens.add(lock.token)
        assert lock.release()
    assert len(tokens) == 5


def test_release_frees_the_lock(client: Redis, name: str) -> None:
    lock = RedisLock(client, name, ttl_seconds=30)
    lock.acquire()

    assert lock.release() is True
    assert client.exists(lock.key) == 0
    assert RedisLock(client, name, ttl_seconds=30).acquire() is True


def test_non_owner_cannot_release(client: Redis, name: str) -> None:
    """Lock ownership: a release with the wrong token leaves the lock alone."""
    owner = RedisLock(client, name, ttl_seconds=30)
    owner.acquire()
    impostor = RedisLock(client, name, ttl_seconds=30)
    impostor.token = "not-the-owner"

    assert impostor.release() is False
    assert client.get(owner.key) == owner.token


def test_release_without_acquire_is_a_no_op(client: Redis, name: str) -> None:
    assert RedisLock(client, name, ttl_seconds=30).release() is False


def test_lock_expires_and_can_be_reacquired(client: Redis, name: str) -> None:
    """A crashed holder never releases; the TTL frees the lock."""
    crashed = RedisLock(client, name, ttl_seconds=1)
    assert crashed.acquire()

    time.sleep(1.2)

    assert client.exists(crashed.key) == 0
    assert RedisLock(client, name, ttl_seconds=30).acquire() is True


def test_expired_holder_cannot_release_the_new_holders_lock(
    client: Redis, name: str
) -> None:
    """The race the Lua script exists for: A's lock expires, B acquires, A
    finishes and releases. A plain DEL would delete B's lock."""
    slow = RedisLock(client, name, ttl_seconds=1)
    slow.acquire()
    time.sleep(1.2)
    new_holder = RedisLock(client, name, ttl_seconds=30)
    assert new_holder.acquire()

    assert slow.release() is False
    assert client.get(new_holder.key) == new_holder.token


def test_context_manager_releases_on_exception(client: Redis, name: str) -> None:
    with pytest.raises(RuntimeError), RedisLock(client, name, ttl_seconds=30) as lock:
        assert lock.acquired
        raise RuntimeError("job failed")
    assert client.exists(lock_key(name)) == 0


def test_context_manager_reports_not_acquired(client: Redis, name: str) -> None:
    holder = RedisLock(client, name, ttl_seconds=30)
    holder.acquire()
    with RedisLock(client, name, ttl_seconds=30) as lock:
        assert lock.acquired is False
    assert client.get(holder.key) == holder.token  # untouched


def test_redis_down_acquire_raises_release_does_not() -> None:
    dead = Redis(host="127.0.0.1", port=1, socket_connect_timeout=0.2)
    lock = RedisLock(dead, "test:down", ttl_seconds=30)

    with pytest.raises(RedisError):
        lock.acquire()

    lock.token = "pretend-held"
    assert lock.release() is False  # logged, never raised


def test_ttl_must_be_positive(client: Redis) -> None:
    with pytest.raises(ValueError):
        RedisLock(client, "test:x", ttl_seconds=0)
