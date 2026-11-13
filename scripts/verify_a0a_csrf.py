"""Real-container CSRF negative checks for session-backed write endpoints.

Creates a minimal team/project fixture, logs in, then verifies that a
state-changing endpoint rejects missing and incorrect CSRF headers while
accepting the matching token from the login response.
"""

from __future__ import annotations

import http.cookiejar
import json
import subprocess
import sys
import urllib.error
import urllib.request
import uuid
from pathlib import Path

BASE = "http://127.0.0.1:8090"
PG_CONTAINER = "embedded-ai-coding-postgres-1"
API_CONTAINER = "embedded-ai-coding-control-api-1"
ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "CSRF#2026"
ORG_SLUG = "a0a-csrf-verify"
TEAM_SLUG = "csrf-a"
EMAIL = "a0a-csrf-admin@example.com"

CLEANUP = """
delete from control.conversations where title like 'csrf-%';
delete from control.projects where slug like 'csrf-%';
delete from control.auth_sessions where user_id in
  (select id from control.users where email like 'a0a-csrf-%@example.com');
delete from control.team_memberships where user_id in
  (select id from control.users where email like 'a0a-csrf-%@example.com');
delete from control.team_memberships where team_id in
  (select id from control.teams where slug like 'csrf-%');
delete from control.users where email like 'a0a-csrf-%@example.com';
delete from control.teams where slug like 'csrf-%';
delete from control.organizations where slug = 'a0a-csrf-verify';
"""


def psql(sql: str) -> bool:
    result = subprocess.run(
        ["docker", "exec", "-i", PG_CONTAINER, "psql", "-U", "rag", "-d", "control",
         "-v", "ON_ERROR_STOP=1"],
        input=sql, capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=120,
    )
    if result.returncode:
        print("psql failed:", (result.stdout + result.stderr)[-400:], file=sys.stderr)
    return result.returncode == 0


def post_conversation(team: str, project: str, cookie: str,
                      csrf: str | None = None) -> tuple[int, dict]:
    headers = {"Content-Type": "application/json", "Cookie": cookie}
    if csrf is not None:
        headers["X-CSRF-Token"] = csrf
    request = urllib.request.Request(
        f"{BASE}/api/v1/teams/{team}/projects/{project}/conversations",
        data=json.dumps({"title": "csrf-probe"}).encode(),
        headers=headers,
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=10) as response:
            return response.status, json.loads(response.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode() or "{}")


def main() -> int:
    org, team, user, project = (str(uuid.uuid4()) for _ in range(4))
    if not psql(CLEANUP):
        return 1
    result = 1

    try:
        password_hash = subprocess.run(
            ["docker", "exec", "-i", API_CONTAINER, "python", "-c",
             f"from app.security import hash_password; print(hash_password({PASSWORD!r}))"],
            capture_output=True, text=True, timeout=60,
        ).stdout.strip()
        fixture = f"""
insert into control.organizations (id, slug, name)
values ('{org}','{ORG_SLUG}','CSRF Verify');
insert into control.teams (id, org_id, slug, name)
values ('{team}','{org}','{TEAM_SLUG}','CSRF Team');
insert into control.users (id, email, password_hash, display_name)
values ('{user}','{EMAIL}','{password_hash}','csrf');
insert into control.team_memberships (team_id, user_id, role)
values ('{team}','{user}','admin');
insert into control.projects (id, team_id, owner_id, slug, name)
values ('{project}','{team}','{user}','csrf-proj','CSRF Project');
"""
        if not psql(fixture):
            return 1

        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(jar)
        )
        login = urllib.request.Request(
            f"{BASE}/api/v1/auth/login",
            data=json.dumps({"email": EMAIL, "password": PASSWORD}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with opener.open(login, timeout=10) as response:
            csrf = str(json.loads(response.read().decode())["csrf_token"])
        cookie = "; ".join(f"{c.name}={c.value}" for c in jar)

        missing_code, _ = post_conversation(team, project, cookie)
        wrong_code, _ = post_conversation(team, project, cookie, "wrong-csrf-token")
        good_code, good = post_conversation(team, project, cookie, csrf)

        checks = [
            ("missing CSRF header rejected", missing_code == 403),
            ("wrong CSRF header rejected", wrong_code == 403),
            ("matching CSRF header accepted", good_code == 201 and good.get("title") == "csrf-probe"),
        ]
        for label, ok in checks:
            print(f"{'PASS' if ok else 'FAIL'}  {label}")
        failed = any(not ok for _, ok in checks)
        if failed:
            print("codes:", missing_code, wrong_code, good_code, file=sys.stderr)
        print("\n=== A0a CSRF negatives PASSED ===" if not failed else "")
        result = 1 if failed else 0
    finally:
        cleanup_ok = psql(CLEANUP)
        print("fixture cleanup:", "OK" if cleanup_ok else "FAILED")
        if not cleanup_ok:
            result = 1
    return result


if __name__ == "__main__":
    raise SystemExit(main())
