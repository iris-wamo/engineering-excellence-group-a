"""S5-10: reminder settings come from the environment and are validated."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.core.config import Settings


def test_defaults_are_hourly_with_a_day_threshold_and_window() -> None:
    """Declared defaults (independent of any local .env)."""
    fields = Settings.model_fields
    assert fields["UNREAD_REMINDER_INTERVAL_SECONDS"].default == 3600
    assert fields["UNREAD_REMINDER_THRESHOLD_SECONDS"].default == 86400
    assert fields["UNREAD_REMINDER_WINDOW_SECONDS"].default == 86400
    assert fields["UNREAD_REMINDER_MAX_AGE_SECONDS"].default == 30 * 86400
    assert (
        fields["UNREAD_REMINDER_LOCK_TTL_SECONDS"].default
        > fields["CELERY_TASK_TIME_LIMIT"].default
    )


def test_demo_values_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UNREAD_REMINDER_INTERVAL_SECONDS", "60")
    monkeypatch.setenv("UNREAD_REMINDER_THRESHOLD_SECONDS", "120")
    monkeypatch.setenv("UNREAD_REMINDER_WINDOW_SECONDS", "600")
    monkeypatch.setenv("UNREAD_REMINDER_LOCK_TTL_SECONDS", "90")
    s = Settings()
    assert s.UNREAD_REMINDER_INTERVAL_SECONDS == 60
    assert s.UNREAD_REMINDER_THRESHOLD_SECONDS == 120
    assert s.UNREAD_REMINDER_WINDOW_SECONDS == 600
    assert s.UNREAD_REMINDER_LOCK_TTL_SECONDS == 90


def test_lock_ttl_must_outlive_the_task_time_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CELERY_TASK_TIME_LIMIT", "60")
    monkeypatch.setenv("UNREAD_REMINDER_LOCK_TTL_SECONDS", "60")
    with pytest.raises(ValidationError, match="UNREAD_REMINDER_LOCK_TTL_SECONDS"):
        Settings()


def test_max_age_must_exceed_threshold(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("UNREAD_REMINDER_THRESHOLD_SECONDS", "1000")
    monkeypatch.setenv("UNREAD_REMINDER_MAX_AGE_SECONDS", "1000")
    with pytest.raises(ValidationError, match="UNREAD_REMINDER_MAX_AGE_SECONDS"):
        Settings()


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("UNREAD_REMINDER_INTERVAL_SECONDS", "0"),
        ("UNREAD_REMINDER_THRESHOLD_SECONDS", "0"),
        ("UNREAD_REMINDER_WINDOW_SECONDS", "59"),
        ("UNREAD_REMINDER_BATCH_SIZE", "0"),
    ],
)
def test_rejects_out_of_range_values(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError):
        Settings()
