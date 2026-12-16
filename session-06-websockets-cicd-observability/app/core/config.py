from __future__ import annotations

from typing import Literal

from pydantic import Field, field_validator, model_validator
from taskflow_shared.config import BaseAppConfig


class Settings(BaseAppConfig):
    DB_USER: str = Field(..., alias="POSTGRES_USER")
    DB_PASSWORD: str = Field(..., alias="POSTGRES_PASSWORD")
    DB_HOST: str = Field("localhost", alias="POSTGRES_HOST")
    DB_PORT: int = Field(5432, alias="POSTGRES_PORT")
    DB_NAME: str = Field(..., alias="POSTGRES_DB")
    DATABASE_URL: str | None = None
    TEST_DATABASE_URL: str | None = None

    # API connection pool (app/db/database.py). Workers use NullPool instead.
    DB_POOL_SIZE: int = Field(5, ge=1)
    DB_MAX_OVERFLOW: int = Field(10, ge=0)
    # Seconds to wait for a free pooled connection before failing the request.
    DB_POOL_TIMEOUT_SECONDS: float = Field(10, gt=0)
    # Reopen connections older than this, before a proxy or firewall drops them.
    DB_POOL_RECYCLE_SECONDS: int = Field(1800, ge=-1)
    # Server-side cap on any single statement, so one slow query cannot hold a
    # connection (and a request) forever. 0 disables it.
    DB_STATEMENT_TIMEOUT_MS: int = Field(10_000, ge=0)

    REDIS_URL: str = "redis://localhost:6379/0"

    # Celery: broker and result backend use separate Redis logical databases
    # (/0 stays the app cache) so flushing one never wipes queued jobs or results.
    CELERY_BROKER_URL: str = "redis://localhost:6379/1"
    CELERY_RESULT_BACKEND: str = "redis://localhost:6379/2"
    CELERY_TASK_TIME_LIMIT: int = Field(60, ge=1)
    CELERY_TASK_SOFT_TIME_LIMIT: int = Field(50, ge=1)

    LOG_LEVEL: str = "INFO"
    TRACING_EXPORTER: Literal["none", "console", "otlp"] = "none"
    TRACING_SERVICE_NAME: str = "taskflow-api"
    CELERY_METRICS_PORT: int = Field(9808, ge=0, le=65535)
    METRICS_TOKEN: str = ""

    # Assignment notification job (S5-09). Fail the first N attempts of every
    # job with a transient error so retries are reproducible. 0 = disabled.
    NOTIFICATION_FAIL_FIRST_N: int = Field(0, ge=0)

    # Transactional outbox relay (#84), run by Celery Beat: resends task events
    # and notification jobs the request could not send (Redis/broker down).
    OUTBOX_RELAY_INTERVAL_SECONDS: float = Field(10, ge=1)
    # Rows younger than this are left to the request that wrote them.
    OUTBOX_RELAY_GRACE_SECONDS: int = Field(5, ge=0)
    OUTBOX_RELAY_BATCH_SIZE: int = Field(100, ge=1, le=10_000)
    # Sent rows are deleted after this long.
    OUTBOX_RETENTION_HOURS: int = Field(24, ge=1)

    # Unread-notification reminders (S5-10), run by Celery Beat.
    # How often Beat enqueues the job (hourly; 60 for the demo).
    UNREAD_REMINDER_INTERVAL_SECONDS: float = Field(3600, ge=1)
    # A notification qualifies once it has been unread for longer than this.
    UNREAD_REMINDER_THRESHOLD_SECONDS: int = Field(86400, ge=1)
    # At most one reminder per user per window (fixed, epoch-aligned buckets).
    UNREAD_REMINDER_WINDOW_SECONDS: int = Field(86400, ge=60)
    # Ignore notifications older than this: bounds the scan and avoids
    # reminding about long-abandoned items.
    UNREAD_REMINDER_MAX_AGE_SECONDS: int = Field(30 * 86400, ge=1)
    # Users handled per query page (keyset pagination).
    UNREAD_REMINDER_BATCH_SIZE: int = Field(500, ge=1, le=10_000)
    # Overlap lock TTL. Must outlive the hard task time limit, so a running
    # job never loses its lock; a crashed run frees it after the TTL.
    UNREAD_REMINDER_LOCK_TTL_SECONDS: int = Field(300, ge=1)

    # JWT authentication (access tokens only, no refresh tokens)
    JWT_SECRET_KEY: str = Field(..., min_length=32)
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = Field(30, ge=1)
    WEBSOCKET_ALLOWED_ORIGINS: str = ""

    @property
    def websocket_allowed_origins(self) -> frozenset[str]:
        """Configured exact origins allowed to open browser WebSockets."""
        return frozenset(
            origin.strip()
            for origin in self.WEBSOCKET_ALLOWED_ORIGINS.split(",")
            if origin.strip()
        )

    # MongoDB Settings
    MONGO_HOST: str = Field("localhost", alias="MONGO_HOST")
    MONGO_PORT: int = Field(27017, alias="MONGO_PORT")
    MONGO_DB_NAME: str = Field("taskflow_imports", alias="MONGO_DB_NAME")
    MONGO_URI: str | None = None

    # /tasks/summary fake external call
    SUMMARY_EXTERNAL_DELAY_SECONDS: float = Field(0.3, ge=0)
    SUMMARY_EXTERNAL_TIMEOUT_SECONDS: float = Field(1.0, gt=0)
    SUMMARY_EXTERNAL_FAIL: bool = False

    # /tasks/summary Redis cache
    SUMMARY_CACHE_TTL_SECONDS: int = Field(60, ge=1)
    SUMMARY_CACHE_TIMEOUT_SECONDS: float = Field(0.5, gt=0)

    @field_validator("MONGO_URI", mode="before")
    @classmethod
    def build_mongo_uri(cls, value, info):
        if value:
            return value
        data = info.data
        host = data.get("MONGO_HOST", "localhost")
        port = data.get("MONGO_PORT", 27017)
        return f"mongodb://{host}:{port}"

    @field_validator("DATABASE_URL", mode="before")
    @classmethod
    def build_database_url(cls, value, info):
        if value:
            return value

        data = info.data
        user = data.get("DB_USER")
        password = data.get("DB_PASSWORD")
        host = data.get("DB_HOST")
        port = data.get("DB_PORT")
        name = data.get("DB_NAME")

        if not all([user, password, host, port, name]):
            raise ValueError("Missing PostgreSQL database configuration")

        return f"postgresql+asyncpg://{user}:{password}@{host}:{port}/{name}"

    @field_validator("TEST_DATABASE_URL", mode="before")
    @classmethod
    def build_test_database_url(cls, value, info):
        if value:
            return value

        data = info.data
        user = data.get("DB_USER")
        password = data.get("DB_PASSWORD")
        host = data.get("DB_HOST")
        port = data.get("DB_PORT")

        if not all([user, password, host, port]):
            raise ValueError(
                "Missing PostgreSQL database configuration for TEST_DATABASE_URL"
            )

        return f"postgresql+asyncpg://{user}:{password}@{host}:{port}/taskflow_test"

    @model_validator(mode="after")
    def _check_reminder_settings(self) -> Settings:
        if self.UNREAD_REMINDER_LOCK_TTL_SECONDS <= self.CELERY_TASK_TIME_LIMIT:
            raise ValueError(
                "UNREAD_REMINDER_LOCK_TTL_SECONDS must be greater than "
                "CELERY_TASK_TIME_LIMIT, or the lock can expire while a run is "
                "still active and a second run would overlap it"
            )
        if (
            self.UNREAD_REMINDER_MAX_AGE_SECONDS
            <= self.UNREAD_REMINDER_THRESHOLD_SECONDS
        ):
            raise ValueError(
                "UNREAD_REMINDER_MAX_AGE_SECONDS must be greater than "
                "UNREAD_REMINDER_THRESHOLD_SECONDS, or nothing can qualify"
            )
        return self

    @property
    def test_database_url(self) -> str:
        """Return the dedicated test database URL. Raises ValueError if not configured."""
        if not self.TEST_DATABASE_URL:
            raise ValueError("TEST_DATABASE_URL is not configured")
        return self.TEST_DATABASE_URL


settings = Settings()
