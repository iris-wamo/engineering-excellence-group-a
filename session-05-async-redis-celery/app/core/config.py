from __future__ import annotations

from pydantic import Field, field_validator
from taskflow_shared.config import BaseAppConfig


class Settings(BaseAppConfig):
    DB_USER: str = Field(..., alias="POSTGRES_USER")
    DB_PASSWORD: str = Field(..., alias="POSTGRES_PASSWORD")
    DB_HOST: str = Field("localhost", alias="POSTGRES_HOST")
    DB_PORT: int = Field(5432, alias="POSTGRES_PORT")
    DB_NAME: str = Field(..., alias="POSTGRES_DB")
    DATABASE_URL: str | None = None
    TEST_DATABASE_URL: str | None = None

    REDIS_URL: str = "redis://localhost:6379/0"

    # Celery: broker and result backend use separate Redis logical databases
    # (/0 stays the app cache) so flushing one never wipes queued jobs or results.
    CELERY_BROKER_URL: str = "redis://localhost:6379/1"
    CELERY_RESULT_BACKEND: str = "redis://localhost:6379/2"
    CELERY_TASK_TIME_LIMIT: int = Field(60, ge=1)
    CELERY_TASK_SOFT_TIME_LIMIT: int = Field(50, ge=1)

    # Assignment notification job (S5-09). Fail the first N attempts of every
    # job with a transient error so retries are reproducible. 0 = disabled.
    NOTIFICATION_FAIL_FIRST_N: int = Field(0, ge=0)

    # JWT authentication (access tokens only, no refresh tokens)
    JWT_SECRET_KEY: str = Field(..., min_length=32)
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = Field(30, ge=1)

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

    @property
    def test_database_url(self) -> str:
        """Return the dedicated test database URL. Raises ValueError if not configured."""
        if not self.TEST_DATABASE_URL:
            raise ValueError("TEST_DATABASE_URL is not configured")
        return self.TEST_DATABASE_URL


settings = Settings()
