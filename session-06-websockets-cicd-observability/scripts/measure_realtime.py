from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import math
import time
from datetime import UTC, datetime
from typing import Any

import httpx
import websockets
from websockets.typing import Origin

from scripts.realtime_demo import build_websocket_url, login_user


async def _connect(
    *,
    api_base_url: str,
    project_id: str,
    token: str,
    origin: str,
) -> Any:
    socket = await websockets.connect(
        build_websocket_url(api_base_url, project_id, token),
        origin=Origin(origin),
        max_size=65_536,
        ping_interval=20,
        ping_timeout=20,
    )
    await socket.send(json.dumps({"type": "subscribe", "project_id": project_id}))
    acknowledgement = json.loads(await asyncio.wait_for(socket.recv(), timeout=5))
    if (
        not isinstance(acknowledgement, dict)
        or acknowledgement.get("type") != "subscribed"
    ):
        await socket.close()
        raise RuntimeError("A WebSocket client was not authorized to subscribe")
    return socket


async def _collect_latencies(
    socket: Any, task_ids: set[str], latencies_ms: dict[str, float]
) -> None:
    event_ids: set[str] = set()
    while len(latencies_ms) < len(task_ids):
        message = json.loads(await socket.recv())
        if not isinstance(message, dict):
            continue
        task_id = message.get("task_id")
        event_id = message.get("event_id")
        occurred_at = message.get("occurred_at")
        if (
            task_id not in task_ids
            or not isinstance(event_id, str)
            or event_id in event_ids
            or not isinstance(occurred_at, str)
        ):
            continue
        event_ids.add(event_id)
        committed_at = datetime.fromisoformat(occurred_at.replace("Z", "+00:00"))
        arrival_at = datetime.now(UTC)
        latencies_ms[task_id] = (arrival_at - committed_at).total_seconds() * 1000


async def _create_tasks(
    http_client: httpx.AsyncClient,
    *,
    api_base_url: str,
    project_id: str,
    manager_token: str,
    member_id: str,
    count: int,
) -> list[str]:
    task_ids = []
    headers = {"Authorization": f"Bearer {manager_token}"}
    for index in range(count):
        response = await http_client.post(
            f"{api_base_url}/tasks",
            headers=headers,
            json={
                "title": f"Realtime measurement {time.time_ns()}-{index}",
                "project_id": project_id,
                "assignee_id": member_id,
                "status": "todo",
            },
        )
        if response.status_code != 201:
            raise RuntimeError(f"Task setup failed with HTTP {response.status_code}")
        task_ids.append(response.json()["id"])
    return task_ids


async def _measure(args: argparse.Namespace) -> None:
    first_username = input("Manager username or email: ").strip()
    first_password = getpass.getpass("Manager password: ")
    second_username = input("Second user username or email: ").strip()
    second_password = getpass.getpass("Second user password: ")
    async with httpx.AsyncClient(timeout=10) as http_client:
        manager_token, manager_id = await login_user(
            http_client,
            args.api_a,
            "Manager",
            first_username,
            first_password,
        )
        member_token, member_id = await login_user(
            http_client,
            args.api_a,
            "Second user",
            second_username,
            second_password,
        )
        if manager_id == member_id:
            raise RuntimeError("Use credentials for two different users")

        task_ids = await _create_tasks(
            http_client,
            api_base_url=args.api_a,
            project_id=args.project_id,
            manager_token=manager_token,
            member_id=member_id,
            count=args.count,
        )
        sockets = await asyncio.gather(
            _connect(
                api_base_url=args.api_a,
                project_id=args.project_id,
                token=manager_token,
                origin=args.origin,
            ),
            _connect(
                api_base_url=args.api_b,
                project_id=args.project_id,
                token=member_token,
                origin=args.origin,
            ),
        )
        latency_samples: list[dict[str, float]] = [{}, {}]
        receivers = [
            asyncio.create_task(
                _collect_latencies(socket, set(task_ids), latency_samples[index])
            )
            for index, socket in enumerate(sockets)
        ]
        await asyncio.sleep(0)
        started = time.perf_counter()
        try:
            headers = {"Authorization": f"Bearer {manager_token}"}
            for task_id in task_ids:
                response = await http_client.patch(
                    f"{args.api_a}/tasks/{task_id}/status",
                    headers=headers,
                    json={"status": "in_progress"},
                )
                if response.status_code != 200:
                    raise RuntimeError(
                        f"Measured update failed with HTTP {response.status_code}"
                    )
            await asyncio.wait_for(asyncio.gather(*receivers), timeout=args.timeout)
        finally:
            for receiver in receivers:
                if not receiver.done():
                    receiver.cancel()
            await asyncio.gather(*receivers, return_exceptions=True)
            await asyncio.gather(*(socket.close() for socket in sockets))
        duration = time.perf_counter() - started

    observations = [
        latency
        for client_samples in latency_samples
        for latency in client_samples.values()
    ]
    if len(observations) != args.count * 2:
        raise RuntimeError(
            f"Expected {args.count * 2} event arrivals; observed {len(observations)}"
        )
    observations.sort()
    p95_index = math.ceil(0.95 * len(observations)) - 1
    print(f"Updates committed: {args.count}")
    print("WebSocket clients: 2 (one per API instance; two distinct users)")
    print(f"Event arrival observations: {len(observations)}")
    print(f"Update-and-delivery duration: {duration:.3f}s")
    print(f"p95 commit-to-client latency: {observations[p95_index]:.2f}ms")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Measure committed task updates delivered to two WebSocket clients"
    )
    parser.add_argument("--api-a", default="http://127.0.0.1:18000")
    parser.add_argument("--api-b", default="http://127.0.0.1:18001")
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--origin", required=True)
    parser.add_argument("--count", type=int, default=50)
    parser.add_argument("--timeout", type=float, default=30)
    args = parser.parse_args()
    if args.count < 1:
        parser.error("--count must be positive")
    asyncio.run(_measure(args))


if __name__ == "__main__":
    main()
