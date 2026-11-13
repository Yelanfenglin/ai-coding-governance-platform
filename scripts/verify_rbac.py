"""A0a D3 RBAC 集成负测（真实 control-api + 真实 PostgreSQL）。

用临时 fixture（1 org / 2 teams / 3 users / 3 memberships）验证
GET /api/v1/teams/{team_id}/overview 的 401 / 404 / 403 / 200 与租户上下文绑定，
无论成功失败都在 finally 里按固定前缀清理，不留下任何测试数据。

用法：
    python scripts/verify_rbac.py
    python scripts/verify_rbac.py --base-url http://127.0.0.1:8090 \
        --pg-container embedded-ai-coding-postgres-1 \
        --api-container embedded-ai-coding-control-api-1

依赖：docker CLI（用于 psql / argon2 hash）、标准库 urllib。会用 --noproxy 语义
直连本机地址，绕过会话 HTTP 代理。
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

PASSWORD = "RbacVerify#2026"
ORG_SLUG = "a0a-rbac-verify"
TEAM_SLUGS = ("rbac-a", "rbac-b")
EMAIL_PREFIX = "a0a-rbac-"

CLEANUP = """
delete from control.auth_sessions where user_id in
  (select id from control.users where email like 'a0a-rbac-%@example.com');
delete from control.team_memberships where user_id in
  (select id from control.users where email like 'a0a-rbac-%@example.com');
delete from control.team_memberships where team_id in
  (select id from control.teams where slug in ('rbac-a','rbac-b'));
delete from control.users where email like 'a0a-rbac-%@example.com';
delete from control.teams where slug in ('rbac-a','rbac-b');
delete from control.organizations where slug = 'a0a-rbac-verify';
"""


def _dexec(container: str, args: list[str], sql: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", "exec", "-i", container, *args],
        input=sql,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=90,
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
        r = psql(CLEANUP)  # 清掉上一次异常中断可能留下的 fixture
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
insert into control.organizations (id, slug, name) values ('{org}','{ORG_SLUG}','RBAC Verify');
insert into control.teams (id, org_id, slug, name) values
  ('{team_a}','{org}','{TEAM_SLUGS[0]}','RBAC Team A'),
  ('{team_b}','{org}','{TEAM_SLUGS[1]}','RBAC Team B');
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
        print("PASS  three fixture logins -> 200")

        path_a = f"/api/v1/teams/{team_a}/overview"
        path_b = f"/api/v1/teams/{team_b}/overview"
        cases = [
            ("anonymous -> 401", _opener(), path_a, 401),
            ("other-team admin -> 404", clients["outsider"], path_a, 404),
            ("same-team viewer -> 403", clients["viewer"], path_a, 403),
            ("admin on another team -> 404", clients["admin"], path_b, 404),
        ]
        for label, op, path, expected in cases:
            code, _ = _call(op, args.base_url, "GET", path)
            print(f"{'PASS' if code == expected else 'FAIL'}  {label} (got {code})")
            if code != expected:
                return 1

        code, body = _call(clients["admin"], args.base_url, "GET", path_a)
        ok = (
            code == 200
            and body.get("tenant_context") == team_a
            and body.get("slug") == TEAM_SLUGS[0]
            and "visible_tickets" in body
        )
        print(f"{'PASS' if ok else 'FAIL'}  same-team admin -> 200 with tenant context {body}")
        if not ok:
            return 1

        print("\n=== D3 RBAC integration negative tests PASSED ===")
        return 0
    finally:
        r = psql(CLEANUP)
        print("fixture cleanup:", "OK" if r.returncode == 0 else "FAILED")
        if r.returncode:
            print((r.stdout + r.stderr)[-400:], file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())
