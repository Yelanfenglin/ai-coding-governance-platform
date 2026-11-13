"""A0b drain 授权验收：团队 admin 不能 drain，平台管理员才行。"""

from __future__ import annotations

import json
import subprocess
import urllib.error
import urllib.request
from http.cookiejar import CookieJar

BASE = "http://127.0.0.1:8090"
EMAIL = "dev@example.com"
PASSWORD = "Passw0rd!demo"
PG = "embedded-ai-coding-postgres-1"


def _psql(sql: str) -> None:
    subprocess.run(
        ["docker", "exec", PG, "psql", "-U", "rag", "-d", "control",
         "-v", "ON_ERROR_STOP=1", "-c", sql],
        capture_output=True, text=True, timeout=60,
    )


class _Client:
    def __init__(self) -> None:
        self.jar = CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar)
        )
        self.csrf = ""

    def call(self, method: str, path: str, body: dict | None = None) -> tuple[int, object]:
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(
            f"{BASE}{path}", data=data, method=method,
            headers={"content-type": "application/json", "X-CSRF-Token": self.csrf},
        )
        try:
            with self.opener.open(request, timeout=15) as response:
                return response.status, json.loads(response.read() or b"null")
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, json.loads(exc.read() or b"null")
            except Exception:  # noqa: BLE001
                return exc.code, None


def main() -> int:
    checks: list[tuple[str, bool]] = []
    client = _Client()
    _psql("update control.users set is_platform_admin = false")
    try:
        code, body = client.call(
            "POST", "/api/v1/auth/login", {"email": EMAIL, "password": PASSWORD}
        )
        client.csrf = str((body or {}).get("csrf_token", ""))
        checks.append(("login", code == 200))

        code, _ = client.call("POST", "/api/v1/admin/drain", {"reason": "test"})
        checks.append(("team admin cannot drain -> 403", code == 403))

        _psql(f"update control.users set is_platform_admin = true "
              f"where lower(email) = lower('{EMAIL}')")
        code, _ = client.call("POST", "/api/v1/admin/drain", {"reason": "test"})
        checks.append(("platform admin drains -> 200", code == 200))

        code, ready = client.call("GET", "/health/ready")
        checks.append(("ready false while draining",
                       code == 200 and isinstance(ready, dict) and ready.get("ready") is False))

        code, _ = client.call("DELETE", "/api/v1/admin/drain")
        checks.append(("release drain -> 200", code == 200))
    finally:
        _psql("update control.users set is_platform_admin = false")
        _psql("update control.cluster_meta set draining = false, dispatch_enabled = false")

    failed = 0
    for label, ok in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {label}")
        failed += 0 if ok else 1
    if failed:
        print("\n=== A0b platform-admin drain FAILED ===")
        return 1
    print("\n=== A0b platform-admin drain PASSED ===")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
