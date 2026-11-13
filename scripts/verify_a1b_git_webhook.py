"""A1b Git webhook 真实验收：验签、delivery 去重、PR → 待确认工单。"""

from __future__ import annotations

import hashlib
import hmac
import json
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from http.cookiejar import CookieJar

BASE = "http://127.0.0.1:8090"
EMAIL = "dev@example.com"
PASSWORD = "Passw0rd!demo"
SLUG = f"gwh-{int(time.time())}"
REPO = f"org/{SLUG}"
SECRET = "webhook-secret-1234567890"
PG = "embedded-ai-coding-postgres-1"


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


def _post_webhook(
    payload: dict, signature: str, delivery: str, event: str = "pull_request"
) -> tuple[int, object]:
    body = json.dumps(payload).encode()
    request = urllib.request.Request(
        f"{BASE}/api/v1/webhooks/git/gitea", data=body, method="POST",
        headers={
            "content-type": "application/json",
            "X-Gitea-Signature": signature,
            "X-Gitea-Delivery": delivery,
            "X-Gitea-Event": event,
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read() or b"null")
        except Exception:  # noqa: BLE001
            return exc.code, None


def _psql(sql: str) -> None:
    subprocess.run(
        ["docker", "exec", PG, "psql", "-U", "rag", "-d", "control", "-c", sql],
        check=False, capture_output=True, text=True,
    )


def _cleanup() -> None:
    stmts = [
        "delete from control.approvals where ticket_id in "
        "(select t.id from control.tickets t join control.projects p on p.id=t.project_id "
        f"where p.slug like '{SLUG}')",
        "delete from control.ticket_events where ticket_id in "
        "(select t.id from control.tickets t join control.projects p on p.id=t.project_id "
        f"where p.slug like '{SLUG}')",
        "delete from control.dispatch_commands where assignment_id in "
        "(select a.id from control.assignments a join control.tickets t on t.id=a.ticket_id "
        "join control.projects p on p.id=t.project_id "
        f"where p.slug like '{SLUG}')",
        "delete from control.assignments where ticket_id in "
        "(select t.id from control.tickets t join control.projects p on p.id=t.project_id "
        f"where p.slug like '{SLUG}')",
        "delete from control.tickets where project_id in "
        f"(select id from control.projects where slug like '{SLUG}')",
        "delete from control.conversations where project_id in "
        f"(select id from control.projects where slug like '{SLUG}')",
        "delete from control.automation_rules where team_id in "
        f"(select team_id from control.projects where slug like '{SLUG}')",
        "delete from control.git_integrations where external_repo_id like "
        f"'%{SLUG}%'",
        "delete from control.git_deliveries where delivery_id like 'gwh-%'",
        "delete from control.projects where slug like "
        f"'{SLUG}'",
        "delete from control.team_memberships where team_id in "
        f"(select team_id from control.teams where slug like '%{SLUG}%')",
        "delete from control.audit_events where team_id in "
        f"(select team_id from control.teams where slug like '%{SLUG}%')",
        "delete from control.teams where slug like "
        f"'%{SLUG}%'",
    ]
    for statement in stmts:
        _psql(statement)


def main() -> int:
    checks: list[tuple[str, bool]] = []
    client = _Client()
    delivery = f"gwh-{uuid.uuid4()}"
    try:
        code, body = client.call("POST", "/api/v1/auth/login",
                                 {"email": EMAIL, "password": PASSWORD})
        client.csrf = str((body or {}).get("csrf_token", ""))
        checks.append(("login", code == 200))
        code, me = client.call("GET", "/api/v1/auth/me")
        team = me["teams"][0]["id"]
        user_id = me["user"]["id"]
        checks.append(("team", code == 200 and bool(team)))

        code, project = client.call(
            "POST", f"/api/v1/teams/{team}/projects", {"slug": SLUG, "name": SLUG}
        )
        project_id = project["id"]
        checks.append(("project", code in (200, 201)))

        code, _ = client.call(
            "POST", f"/api/v1/teams/{team}/automation/rules",
            {"name": "pr-review", "enabled": True, "trigger_source": "pr_opened",
             "match": {"repo": REPO}, "action": {
                 "project_slug": SLUG,
                 "prompt_template": "Review PR {{title}} by {{author}}",
                 "prompt_class": "internal", "requires_approval": True}},
        )
        checks.append(("rule", code in (200, 201)))

        code, integration = client.call(
            "POST", f"/api/v1/teams/{team}/git-integrations",
            {"provider": "gitea", "project_id": project_id,
             "external_repo_id": REPO, "webhook_secret": SECRET},
        )
        checks.append(("integration", code == 201 and bool(integration.get("id"))))

        # 跨团队抢注同一仓库必须 409（否则会把 secret/team 改绑）
        other_team = str(uuid.uuid4())
        _psql(
            "insert into control.teams (id, org_id, slug, name) "
            f"select '{other_team}', org_id, '{SLUG}-b', '{SLUG}-b' "
            f"from control.teams where id = '{team}'"
        )
        _psql(
            "insert into control.team_memberships (team_id, user_id, role) "
            f"values ('{other_team}', '{user_id}', 'admin')"
        )
        code, other_project = client.call(
            "POST", f"/api/v1/teams/{other_team}/projects",
            {"slug": f"{SLUG}-b", "name": f"{SLUG}-b"},
        )
        checks.append(("other team project", code in (200, 201)))
        code, _ = client.call(
            "POST", f"/api/v1/teams/{other_team}/git-integrations",
            {"provider": "gitea", "project_id": other_project["id"],
             "external_repo_id": REPO, "webhook_secret": SECRET},
        )
        checks.append(("cross-team repo rebind -> 409", code == 409))

        payload = {
            "repository": {"full_name": REPO},
            "pull_request": {
                "number": 42, "title": "fix boot", "body": "closes #1",
                "user": {"login": "alice"}, "labels": [{"name": "bug"}],
                "action": "opened", "merged": False,
            },
            "action": "opened",
        }
        raw = json.dumps(payload).encode()
        signature = hmac.new(SECRET.encode(), raw, hashlib.sha256).hexdigest()

        code, result = _post_webhook(payload, signature, delivery)
        checks.append(("webhook accepted", code == 200 and result.get("created") == 1))
        code, tickets = client.call(
            "GET", f"/api/v1/teams/{team}/projects/{project_id}/tickets"
        )
        items = tickets.get("tickets", []) if isinstance(tickets, dict) else []
        checks.append(("ticket auto_created",
                       len(items) == 1 and items[0].get("auto_created") is True))
        code, detail = client.call(
            "GET", f"/api/v1/teams/{team}/tickets/{items[0]['id']}"
        )
        checks.append(("ticket requires approval",
                       code == 200 and detail.get("status") == "QUEUED"))

        code, replay = _post_webhook(payload, signature, delivery)
        checks.append(("delivery replay deduped",
                       code == 200 and replay.get("duplicate") is True))

        code, bad = _post_webhook(
            payload, "0" * 64, f"gwh-{uuid.uuid4()}"
        )
        checks.append(("bad signature -> 401", code == 401))

        unknown = {
            "repository": {"full_name": "org/unknown"},
            "pull_request": {"number": 1, "action": "opened", "merged": False,
                             "user": {"login": "a"}, "labels": []},
            "action": "opened",
        }
        raw2 = json.dumps(unknown).encode()
        sig2 = hmac.new(SECRET.encode(), raw2, hashlib.sha256).hexdigest()
        code, _ = _post_webhook(unknown, sig2, f"gwh-{uuid.uuid4()}")
        checks.append(("unknown repo -> 404", code == 404))
    finally:
        _cleanup()

    failed = 0
    for label, ok in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {label}")
        failed += 0 if ok else 1
    if failed:
        print("\n=== A1b git webhook FAILED ===")
        return 1
    print("\n=== A1b git webhook PASSED ===")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
