"""asyncpg connection arguments shared by the API and worker engines."""

from __future__ import annotations

from typing import Any

from app.core.config import settings


def connect_args(application_name: str) -> dict[str, Any]:
    """Name the connection (visible in pg_stat_activity) and cap statement time."""
    server_settings = {"application_name": application_name}
    if settings.DB_STATEMENT_TIMEOUT_MS:
        server_settings["statement_timeout"] = str(settings.DB_STATEMENT_TIMEOUT_MS)
    return {"server_settings": server_settings}
