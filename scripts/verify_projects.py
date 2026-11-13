"""A0a D4 项目端点集成负测（真实 control-api + 真实 PostgreSQL）。

重点验证：projects 表没有 RLS，端点必须显式按 team_id 过滤，
否则 RBAC 过了也会跨团队泄露数据。临时 fixture 无论成败都在 finally 清理。

用法：python scripts/verify_projects.py
"""

from __future__ import annotations

import argparse
import http.cookiejar
import json
import subprocess
import sys
import urllib.error
import urllib.request
import uuid

from control_e2e import apply_csrf

PASSWORD = "ProjectsVerify#2026"
ORG_SLUG = "a0a-projects-verify"
TEAM_SLUGS = ("d4-a", "d4-b")
EMAIL_PREFIX = "a0a-d4-"

CLEANUP = """
delete from control.auth_sessions where user_id in
  (select id from control.users where email like 'a0a-d4-%@example.com');
delete from control.projects where team_id in
  (select id from control.teams where slug in ('d4-a','d4-b'));
delete from control.team_memberships where user_id in
  (select id from control.users where email like 'a0a-d4-%@example.com');
delete from control.team_memberships where team_id in
  (select id from control.teams where slug in ('d4-a','d4-b'));
delete from control.users where email like 'a0a-d4-%@example.com';
delete from control.teams where slug in ('d4-a','d4-b');
delete from control.organizations where slug = 'a0a-projects-verify';
"""


def _dexec(container: str, args: list[str], sql: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", "exec", "-i", container, *args], input=sql,
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90,
    )


def _opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
    )


def _call(op: urllib.request.OpenerDirector, base: str, method: str, path: str,
          body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    headers = apply_csrf(headers, method, opener=op)
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with op.open(req, timeout=10) as response:
            return response.status, json.loads(response.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode() or "{}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8090")
    parser.add_argument("--pg-container", default="embedded-ai-coding-postgres-1")
    parser.add_argument("--api-container", default="embedded-ai-coding-control-api-1")
    parser.add_argument("--db", default="control")
    parser.add_argument("--db-user", default="rag")
    args = parser.parse_args()

    def psql(sql: str) -> subprocess.CompletedProcess:
        return _dexec(args.pg_container,
                      ["psql", "-U", args.db_user, "-d", args.db, "-v", "ON_ERROR_STOP=1"], sql)

    org, team_a, team_b = (str(uuid.uuid4()) for _ in range(3))
    u_admin, u_viewer, u_outsider = (str(uuid.uuid4()) for _ in range(3))
    emails = {
        u_admin: f"{EMAIL_PREFIX}admin@example.com",
        u_viewer: f"{EMAIL_PREFIX}viewer@example.com",
        u_outsider: f"{EMAIL_PREFIX}outsider@example.com",
    }

    try:
        r = psql(CLEANUP)
        if r.returncode:
            print("pre-clean failed:", (r.stdout + r.stderr)[-400:], file=sys.stderr)
            return 1

        h = _dexec(
            args.api_container,
            ["python", "-c",
             f"from app.security import hash_password; print(hash_password({PASSWORD!r}))"],
        )
        if h.returncode:
            print("argon2 hash generation failed:", h.stderr[-400:], file=sys.stderr)
            return 1
        phash = h.stdout.strip()
        rows = ",\n  ".join(
            f"('{uid}', '{email}', '{phash}', '{email.split('@')[0]}')"
            for uid, email in emails.items()
        )
        fixture = f"""
insert into control.organizations (id, slug, name) values ('{org}','{ORG_SLUG}','D4 Verify');
insert into control.teams (id, org_id, slug, name) values
  ('{team_a}','{org}','{TEAM_SLUGS[0]}','D4 Team A'),
  ('{team_b}','{org}','{TEAM_SLUGS[1]}','D4 Team B');
insert into control.users (id, email, password_hash, display_name) values
  {rows};
insert into control.team_memberships (team_id, user_id, role) values
  ('{team_a}','{u_admin}','admin'),
  ('{team_a}','{u_viewer}','viewer'),
  ('{team_b}','{u_outsider}','admin');
"""
        r = psql(fixture)
        if r.returncode:
            print("fixture insert failed:", (r.stdout + r.stderr)[-600:], file=sys.stderr)
            return 1

        clients: dict[str, urllib.request.OpenerDirector] = {}
        for label, uid in (("admin", u_admin), ("viewer", u_viewer), ("outsider", u_outsider)):
            op = _opener()
            code, _ = _call(op, args.base_url, "POST", "/api/v1/auth/login",
                            {"email": emails[uid], "password": PASSWORD})
            if code != 200:
                print(f"FAIL login {label}: {code}", file=sys.stderr)
                return 1
            clients[label] = op

        path_a = f"/api/v1/teams/{team_a}/projects"
        path_b = f"/api/v1/teams/{team_b}/projects"
        body = {"slug": "alpha", "name": "Alpha"}

        checks: list[tuple[str, int, bool]] = []
        code, _ = _call(_opener(), args.base_url, "POST", path_a, body)
        checks.append(("anonymous create -> 401", code, code == 401))
        code, _ = _call(clients["viewer"], args.base_url, "POST", path_a, body)
        checks.append(("viewer create -> 403", code, code == 403))
        code, created = _call(clients["admin"], args.base_url, "POST", path_a, body)
        checks.append(("admin create -> 201", code, code == 201 and created.get("slug") == "alpha"))
        project_id = created.get("id")
        code, again = _call(clients["admin"], args.base_url, "POST", path_a, body)
        checks.append(("idempotent replay -> 200 same id", code,
                       code == 200 and again.get("id") == project_id))
        code, listing = _call(clients["admin"], args.base_url, "GET", path_a)
        checks.append(("admin list -> 1 alpha", code,
                       code == 200 and [p["slug"] for p in listing.get("projects", [])] == ["alpha"]))
        code, _ = _call(clients["outsider"], args.base_url, "GET", path_a)
        checks.append(("other-team list -> 404", code, code == 404))
        code, _ = _call(clients["outsider"], args.base_url, "POST", path_b,
                        {"slug": "beta", "name": "Beta"})
        checks.append(("other-team create own -> 201", code, code == 201))
        code, listing_b = _call(clients["outsider"], args.base_url, "GET", path_b)
        slugs_b = [p["slug"] for p in listing_b.get("projects", [])]
        checks.append(("no cross-team leak -> only beta", code,
                       code == 200 and slugs_b == ["beta"]))

        failed = False
        for label, code, ok in checks:
            print(f"{'PASS' if ok else 'FAIL'}  {label} (got {code})")
            failed |= not ok
        if failed:
            return 1
        print("\n=== D4 projects RBAC + idempotency + team scoping PASSED ===")
        return 0
    finally:
        r = psql(CLEANUP)
        print("fixture cleanup:", "OK" if r.returncode == 0 else "FAILED")
        if r.returncode:
            print((r.stdout + r.stderr)[-400:], file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())
