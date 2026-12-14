from __future__ import annotations

import os
import socket
import sys
from collections.abc import Iterator
from pathlib import Path

PING_TIMEOUT_SECONDS = 5.0


def worker_responds(
    hostname: str | None = None, timeout: float = PING_TIMEOUT_SECONDS
) -> bool:
    from app.worker.celery_app import celery_app

    node = f"celery@{hostname or socket.gethostname()}"
    replies = celery_app.control.ping(destination=[node], timeout=timeout)
    return any(node in reply for reply in replies)


def _command_lines(proc: Path) -> Iterator[list[str]]:
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        args = [part for part in raw.decode(errors="replace").split("\0") if part]
        if args:
            yield args


def beat_running(proc: Path = Path("/proc")) -> bool:
    for args in _command_lines(proc):
        if os.path.basename(args[0]) == "uv":
            continue
        if "beat" in args and any("celery" in arg for arg in args):
            return True
    return False


def main(argv: list[str]) -> int:
    if len(argv) != 1 or argv[0] not in {"worker", "beat"}:
        print("usage: python -m app.worker.healthcheck worker|beat", file=sys.stderr)
        return 2
    try:
        healthy = worker_responds() if argv[0] == "worker" else beat_running()
    except Exception as exc:
        print(f"{argv[0]} unhealthy: {type(exc).__name__}", file=sys.stderr)
        return 1
    if not healthy:
        print(f"{argv[0]} unhealthy", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
