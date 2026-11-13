"""A1a 审批真实验收：创建→列表→管理员裁决→重复裁决 409→跨团队 404。"""

from __future__ import annotations

import json
import subprocess
import time
import urllib.error
import urllib.request
from http.cookiejar import CookieJar

BASE = "http://127.0.0.1:8090"
EMAIL = "dev@example.com"
PASSWORD = "Passw0rd!demo"
SLUG = f"apv-{int(time.time())}"
PG = "embedded-ai-coding-postgres-1"


class _Client:
    def __init__(self) -> None:
        self.jar = CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar)
        )
        self.csrf = ""

    def call(
        self, method: str, path: str, body: dict | None = None
    ) -> tuple[int, object]:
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
            except Exception:  # noqa: BLE001 - 错误体不是 JSON 时只保留状态码
                return exc.code, None


def _psql(sql: str) -> None:
    subprocess.run(
        ["docker", "exec", PG, "psql", "-U", "rag", "-d", "control", "-c", sql],
        check=False, capture_output=True, text=True,
    )


def _cleanup() -> None:
    _psql(
        """
        delete from control.audit_events where team_id in
          (select team_id from control.projects where slug like 'apv-%');
        delete from control.approvals where ticket_id in
          (select t.id from control.tickets t join control.projects p on p.id = t.project_id
           where p.slug like 'apv-%');
        delete from control.ticket_events where ticket_id in
          (select t.id from control.tickets t join control.projects p on p.id = t.project_id
           where p.slug like 'apv-%');
        delete from control.event_stream_cursors where stream_id in
          (select t.id from control.tickets t join control.projects p on p.id = t.project_id
           where p.slug like 'apv-%');
        delete from control.tickets where project_id in
          (select id from control.projects where slug like 'apv-%');
        delete from control.conversations where project_id in
          (select id from control.projects where slug like 'apv-%');
        delete from control.projects where slug like 'apv-%';
        """
    )


def main() -> int:
    checks: list[tuple[str, bool]] = []
    client = _Client()
    try:
        code, body = client.call(
            "POST", "/api/v1/auth/login", {"email": EMAIL, "password": PASSWORD}
        )
        checks.append(("login", code == 200))
        client.csrf = str((body or {}).get("csrf_token", ""))

        code, body = client.call("GET", "/api/v1/auth/me")
        teams = (body or {}).get("teams", []) if isinstance(body, dict) else []
        checks.append(("me has team", code == 200 and bool(teams)))
        team = teams[0]["id"] if teams else ""

        code, project = client.call(
            "POST", f"/api/v1/teams/{team}/projects", {"slug": SLUG, "name": SLUG}
        )
        checks.append(("create project", code in (200, 201)))
        project_id = (project or {}).get("id", "")

        code, conversation = client.call(
            "POST", f"/api/v1/teams/{team}/projects/{project_id}/conversations",
            {"title": "approvals"},
        )
        checks.append(("create conversation", code in (200, 201)))

        code, ticket = client.call(
            "POST", f"/api/v1/teams/{team}/projects/{project_id}/tickets",
            {
                "conversation_id": (conversation or {}).get("id", ""),
                "idempotency_key": f"{SLUG}-1",
                "request_hash": SLUG,
                "policy_version": "a1a-approvals",
                "mode": "inline",
                "prompt": "approval verification",
            },
        )
        checks.append(("create ticket", code in (200, 201)))
        ticket_id = (ticket or {}).get("id", "")

        code, approval = client.call(
            "POST", f"/api/v1/teams/{team}/tickets/{ticket_id}/approvals",
            {"action": "merge", "reason": "verify"},
        )
        checks.append(("request approval", code == 201))
        approval_id = (approval or {}).get("id", "")

        code, blocked = client.call(
            "POST", f"/api/v1/teams/{team}/tickets/{ticket_id}/dispatch",
            {
                "device_id": "00000000-0000-0000-0000-000000000001",
                "workspace_binding_id": "00000000-0000-0000-0000-000000000002",
            },
        )
        detail = (blocked or {}).get("detail", {}) if isinstance(blocked, dict) else {}
        checks.append(
            ("pending approval blocks dispatch",
             code == 409 and detail.get("code") == "approval_required")
        )

        code, listing = client.call(
            "GET", f"/api/v1/teams/{team}/tickets/{ticket_id}/approvals"
        )
        items = (listing or {}).get("approvals", []) if isinstance(listing, dict) else []
        checks.append(
            ("list shows pending", code == 200 and len(items) == 1 and items[0]["status"] == "pending")
        )

        code, decided = client.call(
            "POST", f"/api/v1/teams/{team}/approvals/{approval_id}/decide",
            {"decision": "approved"},
        )
        checks.append(("admin decides", code == 200 and (decided or {}).get("status") == "approved"))

        code, _ = client.call(
            "POST", f"/api/v1/teams/{team}/approvals/{approval_id}/decide",
            {"decision": "rejected"},
        )
        checks.append(("double decide -> 409", code == 409))

        code, after = client.call(
            "POST", f"/api/v1/teams/{team}/tickets/{ticket_id}/dispatch",
            {
                "device_id": "00000000-0000-0000-0000-000000000001",
                "workspace_binding_id": "00000000-0000-0000-0000-000000000002",
            },
        )
        after_detail = (after or {}).get("detail", {}) if isinstance(after, dict) else {}
        checks.append(
            ("approved approval clears gate (dispatch_blocked next)",
             code == 409 and after_detail.get("code") == "dispatch_blocked")
        )

        code, _ = client.call(
            "GET", "/api/v1/teams/00000000-0000-0000-0000-000000000000/tickets/"
            f"{ticket_id}/approvals"
        )
        checks.append(("cross-team list -> 404", code == 404))
    finally:
        _cleanup()

    failed = 0
    for label, ok in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {label}")
        failed += 0 if ok else 1
    if failed:
        print("\n=== A1a approvals FAILED ===")
        return 1
    print("\n=== A1a approvals PASSED ===")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
