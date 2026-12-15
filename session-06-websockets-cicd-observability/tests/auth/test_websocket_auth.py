from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import jwt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.api.dependencies.deps import get_session_factory
from app.api.v1.routes import websockets as websocket_routes
from app.auth.permissions import ProjectAccess
from app.auth.roles import ProjectRole, UserRole
from app.auth.tokens import create_access_token
from app.core.config import settings
from app.events.schemas import TaskEvent, TaskEventType
from app.events.websocket_fanout import WebSocketConnectionManager
from app.repositories.user_repository import UserRepository

_ORIGIN = "https://allowed.example"


class _Session:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None


@pytest.fixture
def websocket_context(monkeypatch):
    user_id = uuid.uuid4()
    project_id = uuid.uuid4()
    other_project_id = uuid.uuid4()
    user = SimpleNamespace(id=user_id, role=UserRole.MEMBER)
    memberships = {project_id, other_project_id}
    access_checks: list[uuid.UUID] = []
    app = FastAPI()
    app.include_router(websocket_routes.router)
    app.state.websocket_manager = WebSocketConnectionManager()
    app.dependency_overrides[get_session_factory] = lambda: _Session
    monkeypatch.setattr(
        settings, "WEBSOCKET_ALLOWED_ORIGINS", "https://allowed.example"
    )
    monkeypatch.setattr(UserRepository, "get_by_id", _user_lookup(user))
    monkeypatch.setattr(
        websocket_routes,
        "get_project_access",
        _access_lookup(memberships, access_checks),
    )
    yield SimpleNamespace(
        app=app,
        user=user,
        user_id=user_id,
        project_id=project_id,
        other_project_id=other_project_id,
        memberships=memberships,
        access_checks=access_checks,
        token=create_access_token(user_id, UserRole.MEMBER).token,
    )
    app.dependency_overrides.clear()


def _user_lookup(user):
    async def lookup(_db, user_id):
        return user if user_id == user.id else None

    return lookup


def _access_lookup(memberships, access_checks):
    async def lookup(_db, project_id, _user):
        access_checks.append(project_id)
        if project_id in memberships:
            return ProjectAccess(is_admin=False, project_role=ProjectRole.MEMBER)
        return None

    return lookup


def _url(project_id, token=None):
    url = f"/ws/projects/{project_id}"
    return f"{url}?token={token}" if token is not None else url


def _assert_rejected(client, url, *, origin=_ORIGIN, error_code, close_code):
    with client.websocket_connect(url, headers={"origin": origin}) as socket:
        assert socket.receive_json()["error"]["code"] == error_code
        with pytest.raises(WebSocketDisconnect) as disconnect:
            socket.receive_text()
    assert disconnect.value.code == close_code


@pytest.mark.parametrize(
    ("token", "error_code"),
    [(None, "UNAUTHENTICATED"), ("not-a-jwt", "UNAUTHENTICATED")],
)
def test_missing_or_invalid_token_is_rejected(websocket_context, token, error_code):
    client = TestClient(websocket_context.app)
    _assert_rejected(
        client,
        _url(websocket_context.project_id, token),
        error_code=error_code,
        close_code=4401,
    )


def test_expired_token_is_rejected(websocket_context):
    now = datetime.now(UTC)
    token = jwt.encode(
        {
            "sub": str(websocket_context.user_id),
            "type": "access",
            "iat": now - timedelta(minutes=2),
            "exp": now - timedelta(minutes=1),
        },
        settings.JWT_SECRET_KEY,
        algorithm=settings.JWT_ALGORITHM,
    )
    _assert_rejected(
        TestClient(websocket_context.app),
        _url(websocket_context.project_id, token),
        error_code="UNAUTHENTICATED",
        close_code=4401,
    )


def test_non_member_is_rejected(websocket_context):
    websocket_context.memberships.clear()
    _assert_rejected(
        TestClient(websocket_context.app),
        _url(websocket_context.project_id, websocket_context.token),
        error_code="FORBIDDEN",
        close_code=4403,
    )


def test_disallowed_origin_is_rejected(websocket_context):
    _assert_rejected(
        TestClient(websocket_context.app),
        _url(websocket_context.project_id, websocket_context.token),
        origin="https://attacker.example",
        error_code="ORIGIN_NOT_ALLOWED",
        close_code=4408,
    )


def test_cross_project_subscribe_is_rejected_after_membership_recheck(
    websocket_context,
):
    client = TestClient(websocket_context.app)
    with client.websocket_connect(
        _url(websocket_context.project_id, websocket_context.token),
        headers={"origin": _ORIGIN},
    ) as socket:
        socket.send_json(
            {
                "type": "subscribe",
                "project_id": str(websocket_context.other_project_id),
            }
        )
        assert socket.receive_json()["error"]["code"] == "FORBIDDEN"
        with pytest.raises(WebSocketDisconnect) as disconnect:
            socket.receive_text()

    assert disconnect.value.code == 4403
    assert websocket_context.access_checks == [
        websocket_context.project_id,
        websocket_context.other_project_id,
    ]


def test_membership_revocation_is_checked_on_subscribe(websocket_context):
    client = TestClient(websocket_context.app)
    with client.websocket_connect(
        _url(websocket_context.project_id, websocket_context.token),
        headers={"origin": _ORIGIN},
    ) as socket:
        websocket_context.memberships.remove(websocket_context.project_id)
        socket.send_json(
            {
                "type": "subscribe",
                "project_id": str(websocket_context.project_id),
            }
        )
        assert socket.receive_json()["error"]["code"] == "FORBIDDEN"
        with pytest.raises(WebSocketDisconnect) as disconnect:
            socket.receive_text()

    assert disconnect.value.code == 4403
    assert websocket_context.access_checks == [
        websocket_context.project_id,
        websocket_context.project_id,
    ]


def test_member_subscribes_and_receives_project_event(websocket_context):
    event = TaskEvent(
        type=TaskEventType.STATUS_CHANGED,
        actor_id=websocket_context.user_id,
        task_id=uuid.uuid4(),
        project_id=websocket_context.project_id,
    )
    client = TestClient(websocket_context.app)

    with client.websocket_connect(
        _url(websocket_context.project_id, websocket_context.token),
        headers={"origin": _ORIGIN},
    ) as socket:
        socket.send_json(
            {
                "type": "subscribe",
                "project_id": str(websocket_context.project_id),
            }
        )
        assert socket.receive_json() == {
            "type": "subscribed",
            "project_id": str(websocket_context.project_id),
        }
        socket.portal.call(
            websocket_context.app.state.websocket_manager.broadcast, event
        )
        assert socket.receive_json()["event_id"] == str(event.event_id)
        socket.close()


def test_invalid_messages_return_errors_without_crashing_socket(websocket_context):
    client = TestClient(websocket_context.app)

    with client.websocket_connect(
        _url(websocket_context.project_id, websocket_context.token),
        headers={"origin": _ORIGIN},
    ) as socket:
        socket.send_text("{")
        assert socket.receive_json()["error"]["code"] == "INVALID_MESSAGE"
        socket.send_bytes(b'{"type":"subscribe"}')
        assert socket.receive_json()["error"]["code"] == "INVALID_MESSAGE"
        socket.send_json({"type": "unknown"})
        assert socket.receive_json()["error"]["code"] == "INVALID_MESSAGE"
        socket.send_json(
            {
                "type": "subscribe",
                "project_id": str(websocket_context.project_id),
            }
        )
        assert socket.receive_json()["type"] == "subscribed"
        socket.close()


def test_oversized_message_is_rejected(websocket_context):
    client = TestClient(websocket_context.app)

    with client.websocket_connect(
        _url(websocket_context.project_id, websocket_context.token),
        headers={"origin": _ORIGIN},
    ) as socket:
        socket.send_text("x" * (64 * 1024 + 1))
        assert socket.receive_json()["error"]["code"] == "MESSAGE_TOO_LARGE"
        with pytest.raises(WebSocketDisconnect) as disconnect:
            socket.receive_text()

    assert disconnect.value.code == 1009


def test_message_rate_limit_closes_connection(websocket_context):
    client = TestClient(websocket_context.app)

    with client.websocket_connect(
        _url(websocket_context.project_id, websocket_context.token),
        headers={"origin": _ORIGIN},
    ) as socket:
        for _ in range(60):
            socket.send_json({"type": "unknown"})
            assert socket.receive_json()["error"]["code"] == "INVALID_MESSAGE"
        socket.send_json({"type": "unknown"})
        assert socket.receive_json()["error"]["code"] == "RATE_LIMITED"
        with pytest.raises(WebSocketDisconnect) as disconnect:
            socket.receive_text()

    assert disconnect.value.code == 4429


def test_socket_closes_when_token_expires(websocket_context, monkeypatch):
    now = datetime.now(UTC)
    token = jwt.encode(
        {
            "sub": str(websocket_context.user_id),
            "type": "access",
            "iat": now,
            "exp": now + timedelta(minutes=1),
        },
        settings.JWT_SECRET_KEY,
        algorithm=settings.JWT_ALGORITHM,
    )
    monkeypatch.setattr(
        websocket_routes,
        "datetime",
        SimpleNamespace(now=lambda _tz: now + timedelta(minutes=2)),
    )
    client = TestClient(websocket_context.app)
    with client.websocket_connect(
        _url(websocket_context.project_id, token),
        headers={"origin": _ORIGIN},
    ) as socket:
        assert socket.receive_json()["error"]["code"] == "TOKEN_EXPIRED"
        with pytest.raises(WebSocketDisconnect) as disconnect:
            socket.receive_text()

    assert disconnect.value.code == 4401
