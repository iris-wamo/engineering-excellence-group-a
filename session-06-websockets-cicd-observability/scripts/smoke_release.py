"""Post-deploy API smoke test for a staging release (S6-03).

Readiness proves the process is up and can reach Postgres and Redis. This
proves the API actually works end to end: auth is enforced, a user can sign
up and log in, and an authenticated read returns data.

Standard library only, so it runs anywhere `python3` exists (a developer
machine or a CI runner) without installing the project. Never prints the
password or the token.

    SMOKE_EMAIL=... SMOKE_PASSWORD=... python3 scripts/smoke_release.py \
        --url http://127.0.0.1:8100
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

TIMEOUT_SECONDS = 10


class SmokeCheckError(Exception):
    pass


def request(
    method: str,
    url: str,
    *,
    json_body: dict[str, Any] | None = None,
    form: dict[str, str] | None = None,
    token: str | None = None,
) -> tuple[int, Any]:
    headers = {"Accept": "application/json"}
    data: bytes | None = None
    if json_body is not None:
        data = json.dumps(json_body).encode()
        headers["Content-Type"] = "application/json"
    elif form is not None:
        data = urllib.parse.urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    if token:
        headers["Authorization"] = f"Bearer {token}"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        # URL comes from the release script (loopback staging), not user input.
        with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
            status, raw = resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read()
    try:
        body = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        body = raw.decode(errors="replace")
    return status, body


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  {'ok  ' if ok else 'FAIL'} {name}{f'  ({detail})' if detail else ''}")
    if not ok:
        raise SmokeCheckError(name)


def run(base_url: str, email: str, username: str, password: str) -> None:
    status, _ = request("GET", f"{base_url}/tasks")
    check("GET /tasks without a token is rejected", status == 401, f"HTTP {status}")

    status, _ = request(
        "POST",
        f"{base_url}/auth/signup",
        json_body={
            "name": "Release Smoke",
            "username": username,
            "email": email,
            "password": password,
        },
    )
    # 409: the smoke user already exists from an earlier release (same DB).
    check("POST /auth/signup", status in (201, 409), f"HTTP {status}")

    status, body = request(
        "POST",
        f"{base_url}/auth/login",
        form={"username": username, "password": password},
    )
    token = body.get("access_token") if isinstance(body, dict) else None
    check(
        "POST /auth/login returns a token",
        status == 200 and bool(token),
        f"HTTP {status}",
    )

    status, body = request("GET", f"{base_url}/auth/me", token=token)
    me = body.get("username") if isinstance(body, dict) else None
    check(
        "GET /auth/me is the smoke user",
        status == 200 and me == username,
        f"HTTP {status}",
    )

    status, body = request("GET", f"{base_url}/tasks", token=token)
    check(
        "GET /tasks with a token returns a task list",
        status == 200 and isinstance(body, dict),
        f"HTTP {status}",
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", required=True, help="API base URL")
    args = parser.parse_args()

    password = os.environ.get("SMOKE_PASSWORD", "")
    if len(password) < 6:
        print("SMOKE_PASSWORD (6+ characters) must be set", file=sys.stderr)
        return 2
    email = os.environ.get("SMOKE_EMAIL", "release-smoke@example.com")
    username = os.environ.get("SMOKE_USERNAME", "release-smoke")

    print(f"API smoke test against {args.url}")
    try:
        run(args.url.rstrip("/"), email, username, password)
    except SmokeCheckError as failure:
        print(f"Smoke test FAILED at: {failure}", file=sys.stderr)
        return 1
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        print(
            f"Smoke test FAILED: API unreachable ({type(exc).__name__})",
            file=sys.stderr,
        )
        return 1
    print("Smoke test passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
