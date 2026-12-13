from __future__ import annotations

import asyncio
import getpass
import json
import random
import time
from collections import Counter, deque
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlencode, urlsplit, urlunsplit

import httpx
import websockets
from taskflow_shared.pagination import MAX_PAGE_SIZE
from websockets.exceptions import WebSocketException

MAX_SEEN_EVENT_IDS = 4096
MAX_RECONNECT_DELAY_SECONDS = 30.0
RECONNECT_BASE_DELAY_SECONDS = 0.5
STABLE_CONNECTION_SECONDS = 30.0

FetchSnapshot = Callable[[], Awaitable[list[dict[str, Any]]]]
ConnectFactory = Callable[..., Any]
RetryWait = Callable[[float], Awaitable[None]]
Output = Callable[[str], None]


def reconnect_delay(
    attempt: int, random_value: Callable[[float, float], float] = random.uniform
) -> float:
    if attempt < 0:
        raise ValueError("attempt must be non-negative")
    ceiling = min(
        MAX_RECONNECT_DELAY_SECONDS,
        RECONNECT_BASE_DELAY_SECONDS * (2 ** min(attempt, 16)),
    )
    return random_value(ceiling / 2, ceiling)


def build_websocket_url(api_base_url: str, project_id: str, token: str) -> str:
    parsed = urlsplit(api_base_url.rstrip("/"))
    scheme = {"http": "ws", "https": "wss"}.get(parsed.scheme)
    if scheme is None:
        raise ValueError("API URL must use http or https")
    path = f"/ws/projects/{project_id}"
    query = urlencode({"token": token})
    return urlunsplit((scheme, parsed.netloc, path, query, ""))


class ProjectTaskState:
    def __init__(self, project_id: str) -> None:
        self.project_id = project_id
        self.tasks: dict[str, dict[str, Any]] = {}
        self.seen_event_ids: set[str] = set()
        self._seen_order: deque[str] = deque()
        self.recovering = False
        self.buffered_events: list[dict[str, Any]] = []

    def clear(self) -> None:
        self.tasks.clear()
        self.seen_event_ids.clear()
        self._seen_order.clear()
        self.buffered_events.clear()
        self.recovering = False

    def switch_project(self, project_id: str) -> None:
        self.clear()
        self.project_id = project_id

    def begin_recovery(self) -> None:
        self.recovering = True

    def queue_event(self, event: dict[str, Any]) -> bool:
        if event.get("project_id") != self.project_id:
            return False
        self.buffered_events.append(event)
        return True

    def replace_snapshot(self, tasks: list[dict[str, Any]]) -> None:
        replacement: dict[str, dict[str, Any]] = {}
        for task in tasks:
            task_id = task.get("id")
            revision = task.get("revision")
            if (
                task.get("project_id") == self.project_id
                and isinstance(task_id, str)
                and type(revision) is int
                and revision >= 1
            ):
                replacement[task_id] = dict(task)
        self.tasks = replacement

    def finish_recovery(self, tasks: list[dict[str, Any]]) -> bool:
        self.replace_snapshot(tasks)
        pending = sorted(
            self.buffered_events,
            key=lambda event: (
                str(event.get("task_id")),
                event.get("task_revision")
                if type(event.get("task_revision")) is int
                else 0,
            ),
        )
        self.buffered_events.clear()
        needs_another_snapshot = False
        for event in pending:
            if self.apply_event(event) == "refresh":
                needs_another_snapshot = True
        self.recovering = needs_another_snapshot
        return needs_another_snapshot

    def apply_event(self, event: dict[str, Any]) -> str:
        if event.get("project_id") != self.project_id:
            return "other_project"

        event_id = event.get("event_id")
        if not isinstance(event_id, str):
            return "refresh"
        if event_id in self.seen_event_ids:
            return "duplicate"
        self._remember_event(event_id)

        revision = event.get("task_revision")
        task_id = event.get("task_id")
        task = self.tasks.get(task_id) if isinstance(task_id, str) else None
        if task is None or type(revision) is not int or revision < 1:
            return "refresh"

        current_revision = task.get("revision")
        if type(current_revision) is not int:
            return "refresh"
        if revision <= current_revision:
            return "stale"
        if revision != current_revision + 1:
            return "refresh"

        data = event.get("data")
        if not isinstance(data, dict):
            return "refresh"
        if event.get("type") == "task.status_changed":
            new_status = data.get("to_status")
            if not isinstance(new_status, str):
                return "refresh"
            task["status"] = new_status
        elif event.get("type") == "task.assigned":
            task["assignee_id"] = data.get("assignee_id")
            new_status = data.get("to_status")
            if new_status is not None:
                if not isinstance(new_status, str):
                    return "refresh"
                task["status"] = new_status
        else:
            return "refresh"

        task["revision"] = revision
        occurred_at = event.get("occurred_at")
        if isinstance(occurred_at, str):
            task["updated_at"] = occurred_at
        return "applied"

    def _remember_event(self, event_id: str) -> None:
        self.seen_event_ids.add(event_id)
        self._seen_order.append(event_id)
        if len(self._seen_order) > MAX_SEEN_EVENT_IDS:
            self.seen_event_ids.discard(self._seen_order.popleft())


class DemoAuthorizationError(Exception):
    pass


class RealtimeProjectClient:
    def __init__(
        self,
        *,
        label: str,
        project_id: str,
        token: str,
        origin: str,
        api_base_url: str,
        http_client: httpx.AsyncClient,
        fetch_snapshot: FetchSnapshot | None = None,
        connect_factory: ConnectFactory = websockets.connect,
        retry_wait: RetryWait | None = None,
        random_value: Callable[[float, float], float] = random.uniform,
        output: Output = print,
    ) -> None:
        self.label = label
        self.state = ProjectTaskState(project_id)
        self.token = token
        self.origin = origin
        self.api_base_url = api_base_url.rstrip("/")
        self._http = http_client
        self._fetch_snapshot = fetch_snapshot or self._fetch_project_tasks
        self._connect_factory = connect_factory
        self._retry_wait = retry_wait or self._wait_for_retry_or_change
        self._random_value = random_value
        self._output = output
        self._stop = asyncio.Event()
        self._wake = asyncio.Event()
        self._generation = 0
        self._active_socket: Any = None
        self._recovery_task: asyncio.Task[None] | None = None
        self._last_session_duration = 0.0

    async def run_forever(self) -> None:
        attempt = 0
        while not self._stop.is_set():
            try:
                await self._run_session()
            except DemoAuthorizationError as exc:
                self._output(f"[{self.label}] stopped: {exc}")
                self.stop()
                return
            except (
                httpx.HTTPError,
                OSError,
                TimeoutError,
                WebSocketException,
            ) as exc:
                self._output(
                    f"[{self.label}] connection interrupted ({type(exc).__name__})"
                )

            if self._stop.is_set():
                return
            if self._last_session_duration >= STABLE_CONNECTION_SECONDS:
                attempt = 0

            delay = reconnect_delay(attempt, self._random_value)
            attempt += 1
            self._output(f"[{self.label}] reconnecting in {delay:.2f}s")
            await self._retry_wait(delay)

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    async def switch_project(self, project_id: str) -> None:
        self.state.switch_project(project_id)
        self._generation += 1
        self._wake.set()
        if self._active_socket is not None:
            await self._active_socket.close(code=1000, reason="Project changed")

    async def logout(self) -> None:
        self.stop()
        self._generation += 1
        self.token = ""
        self.state.clear()
        if self._active_socket is not None:
            await self._active_socket.close(code=1000, reason="Logged out")
        if self._recovery_task is not None:
            self._recovery_task.cancel()
            await asyncio.gather(self._recovery_task, return_exceptions=True)
            self._recovery_task = None

    async def _run_session(self) -> None:
        self._last_session_duration = 0.0
        generation = self._generation
        connected_at: float | None = None
        async with self._connect_factory(
            self._websocket_url(),
            origin=self.origin,
            max_size=65_536,
            ping_interval=20,
            ping_timeout=20,
        ) as websocket:
            self._active_socket = websocket
            try:
                await websocket.send(
                    json.dumps(
                        {"type": "subscribe", "project_id": self.state.project_id}
                    )
                )
                acknowledgement = await asyncio.wait_for(websocket.recv(), timeout=5)
                message = self._parse_message(acknowledgement)
                if message.get("type") != "subscribed":
                    error = message.get("error", {})
                    if isinstance(error, dict):
                        raise DemoAuthorizationError(
                            str(error.get("code", "SUBSCRIPTION_REJECTED"))
                        )
                    raise ValueError("WebSocket subscription was not acknowledged")

                connected_at = time.monotonic()
                self.state.begin_recovery()
                self._start_recovery(generation)
                self._output(f"[{self.label}] subscribed; recovering REST state")
                async for raw_message in websocket:
                    self._handle_message(raw_message, generation)
                close_code = getattr(websocket, "close_code", None)
                if close_code in (4401, 4403, 4408):
                    raise DemoAuthorizationError(
                        f"socket closed with code {close_code}"
                    )
            finally:
                if connected_at is not None:
                    self._last_session_duration = time.monotonic() - connected_at
                self._active_socket = None
                recovery_task = self._recovery_task
                if recovery_task is not None:
                    await recovery_task
                    if self._recovery_task is recovery_task:
                        self._recovery_task = None

    def _handle_message(self, raw_message: str | bytes, generation: int) -> None:
        try:
            message = self._parse_message(raw_message)
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
            self._output(f"[{self.label}] ignored malformed WebSocket message")
            return

        error = message.get("error")
        if isinstance(error, dict):
            code = error.get("code")
            if code in {"UNAUTHENTICATED", "TOKEN_EXPIRED", "FORBIDDEN"}:
                raise DemoAuthorizationError(str(code))
            self._output(f"[{self.label}] server error: {code or 'UNKNOWN'}")
            return

        if message.get("type") not in {"task.assigned", "task.status_changed"}:
            return
        if generation != self._generation:
            return

        if self.state.recovering:
            self.state.queue_event(message)
            return

        outcome = self.state.apply_event(message)
        if outcome == "applied":
            self._output(
                f"[{self.label}] {message['type']} task={message['task_id']} "
                f"revision={message['task_revision']}"
            )
        elif outcome == "refresh":
            self._output(f"[{self.label}] event gap; refreshing REST state")
            self.state.begin_recovery()
            self._start_recovery(generation)

    def _start_recovery(self, generation: int) -> None:
        if self._recovery_task is not None and not self._recovery_task.done():
            return
        self.state.begin_recovery()
        self._recovery_task = asyncio.create_task(self._recover_state(generation))

    async def _recover_state(self, generation: int) -> None:
        for attempt in range(3):
            try:
                tasks = await self._fetch_snapshot()
            except (httpx.HTTPError, RuntimeError) as exc:
                self._output(
                    f"[{self.label}] REST recovery failed "
                    f"({type(exc).__name__}); retrying"
                )
                await asyncio.sleep(min(0.5 * (2**attempt), 2.0))
                continue

            if generation != self._generation or self._stop.is_set():
                return
            needs_another_snapshot = self.state.finish_recovery(tasks)
            self._output(
                f"[{self.label}] recovered {len(self.state.tasks)} tasks from REST "
                f"({self._status_summary()})"
            )
            if not needs_another_snapshot:
                return

        self.state.recovering = False
        self.state.buffered_events.clear()
        self._output(f"[{self.label}] REST recovery remained inconsistent")

    def _status_summary(self) -> str:
        counts = Counter(
            str(task.get("status", "unknown")) for task in self.state.tasks.values()
        )
        return ", ".join(
            f"{status}={count}" for status, count in sorted(counts.items())
        )

    async def _fetch_project_tasks(self) -> list[dict[str, Any]]:
        tasks: list[dict[str, Any]] = []
        page = 1
        total: int | None = None
        headers = {"Authorization": f"Bearer {self.token}"}
        while total is None or len(tasks) < total:
            response = await self._http.get(
                f"{self.api_base_url}/tasks",
                params={
                    "project_id": self.state.project_id,
                    "page": page,
                    "page_size": MAX_PAGE_SIZE,
                },
                headers=headers,
            )
            response.raise_for_status()
            payload = response.json()
            items = payload.get("items")
            total_value = payload.get("total")
            if (
                not isinstance(items, list)
                or type(total_value) is not int
                or total_value < 0
            ):
                raise RuntimeError("Task list returned an invalid pagination response")
            tasks.extend(item for item in items if isinstance(item, dict))
            total = total_value
            if len(tasks) >= total:
                break
            if not items:
                raise RuntimeError("Task pagination ended before reaching its total")
            page += 1
        return tasks

    async def _wait_for_retry_or_change(self, delay: float) -> None:
        if self._wake.is_set():
            self._wake.clear()
            return
        try:
            await asyncio.wait_for(self._wake.wait(), timeout=delay)
        except TimeoutError:
            return
        finally:
            self._wake.clear()

    def _websocket_url(self) -> str:
        return build_websocket_url(self.api_base_url, self.state.project_id, self.token)

    @staticmethod
    def _parse_message(raw_message: str | bytes) -> dict[str, Any]:
        message = json.loads(raw_message)
        if not isinstance(message, dict):
            raise ValueError("WebSocket messages must be JSON objects")
        return message


async def login_user(
    http_client: httpx.AsyncClient,
    api_base_url: str,
    label: str,
    username: str,
    password: str,
) -> tuple[str, str]:
    response = await http_client.post(
        f"{api_base_url}/auth/login",
        data={"username": username, "password": password},
    )
    if response.status_code != 200:
        raise RuntimeError(f"{label} login failed with HTTP {response.status_code}")
    token = response.json().get("access_token")
    if not isinstance(token, str):
        raise RuntimeError(f"{label} login response did not contain an access token")
    profile = await http_client.get(
        f"{api_base_url}/auth/me",
        headers={"Authorization": f"Bearer {token}"},
    )
    profile.raise_for_status()
    user_id = profile.json().get("id")
    if not isinstance(user_id, str):
        raise RuntimeError(f"{label} profile response did not contain a user ID")
    return token, user_id


async def _run_demo() -> None:
    api_base_url = input("API base URL [http://127.0.0.1:8000]: ").strip()
    api_base_url = (api_base_url or "http://127.0.0.1:8000").rstrip("/")
    project_id = input("Project UUID: ").strip()
    parsed = urlsplit(api_base_url)
    default_origin = f"{parsed.scheme}://{parsed.netloc}"
    origin = input(f"Allowed Origin [{default_origin}]: ").strip() or default_origin

    credentials = []
    for label in ("User 1", "User 2"):
        username = input(f"{label} username or email: ").strip()
        password = getpass.getpass(f"{label} password: ")
        credentials.append((label, username, password))

    async with httpx.AsyncClient(timeout=10) as http_client:
        users = [
            await login_user(http_client, api_base_url, label, username, password)
            for label, username, password in credentials
        ]
        if users[0][1] == users[1][1]:
            raise RuntimeError("Enter credentials for two different users")

        clients = [
            RealtimeProjectClient(
                label=credentials[index][0],
                project_id=project_id,
                token=users[index][0],
                origin=origin,
                api_base_url=api_base_url,
                http_client=http_client,
            )
            for index in range(2)
        ]
        print("Both users will connect independently. Press Ctrl+C to stop.")
        try:
            await asyncio.gather(*(client.run_forever() for client in clients))
        finally:
            await asyncio.gather(*(client.logout() for client in clients))


if __name__ == "__main__":
    asyncio.run(_run_demo())
