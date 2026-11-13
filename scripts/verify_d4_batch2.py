"""D4 第二批集成负测：conversations + 事件游标 + 状态机（真实容器 + 真实 PG）。

POST /tickets 尚未实现（Prompt 三态待下一批），fixture 直接用 SQL 造两张工单
（一张 inline 占位态、一张 purged），用来验证读接口、CAS 转换、410/409 与事件序列。
临时 fixture 无论成败都在 finally 里清理。

用法：python scripts/verify_d4_batch2.py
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

PASSWORD = "D4Batch2#2026"
ORG_SLUG = "a0a-d4b-verify"
TEAM_SLUGS = ("d4b-a", "d4b-b")
EMAIL_PREFIX = "a0a-d4b-"

CLEANUP_BY_PATTERN = """
delete from control.ticket_events where ticket_id in
  (select id from control.tickets where idempotency_key like 'd4b-%');
delete from control.event_stream_cursors where stream_id in
  (select id from control.tickets where idempotency_key like 'd4b-%');
delete from control.tickets where idempotency_key like 'd4b-%';
delete from control.conversations where title like 'd4b-%';
delete from control.projects where slug in ('d4b-proj-a','d4b-proj-b');
delete from control.auth_sessions where user_id in
  (select id from control.users where email like 'a0a-d4b-%@example.com');
delete from control.team_memberships where user_id in
  (select id from control.users where email like 'a0a-d4b-%@example.com');
delete from control.team_memberships where team_id in
  (select id from control.teams where slug in ('d4b-a','d4b-b'));
delete from control.users where email like 'a0a-d4b-%@example.com';
delete from control.teams where slug in ('d4b-a','d4b-b');
delete from control.organizations where slug = 'a0a-d4b-verify';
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
    proj_a, proj_b, conv_a = (str(uuid.uuid4()) for _ in range(3))
    ticket_inline, ticket_purged = str(uuid.uuid4()), str(uuid.uuid4())
    u_admin, u_outsider = str(uuid.uuid4()), str(uuid.uuid4())
    emails = {
        u_admin: f"{EMAIL_PREFIX}admin@example.com",
        u_outsider: f"{EMAIL_PREFIX}outsider@example.com",
    }

    try:
        r = psql(CLEANUP_BY_PATTERN)
        if r.returncode:
            print("pre-clean failed:", (r.stdout + r.stderr)[-400:], file=sys.stderr)
            return 1
        h = _dexec(args.api_container,
                   ["python", "-c",
                    f"from app.security import hash_password; print(hash_password({PASSWORD!r}))"])
        if h.returncode:
            print("hash generation failed:", h.stderr[-300:], file=sys.stderr)
            return 1
        phash = h.stdout.strip()
        users = ",\n  ".join(
            f"('{uid}', '{email}', '{phash}', '{email.split('@')[0]}')"
            for uid, email in emails.items()
        )
        fixture = f"""
insert into control.organizations (id, slug, name)
  values ('{org}','{ORG_SLUG}','D4 Batch2 Verify');
insert into control.teams (id, org_id, slug, name) values
  ('{team_a}','{org}','{TEAM_SLUGS[0]}','D4B Team A'),
  ('{team_b}','{org}','{TEAM_SLUGS[1]}','D4B Team B');
insert into control.users (id, email, password_hash, display_name) values
  {users};
insert into control.team_memberships (team_id, user_id, role) values
  ('{team_a}','{u_admin}','admin'), ('{team_b}','{u_outsider}','admin');
insert into control.projects (id, team_id, owner_id, slug, name) values
  ('{proj_a}','{team_a}','{u_admin}','d4b-proj-a','D4B Project A'),
  ('{proj_b}','{team_b}','{u_outsider}','d4b-proj-b','D4B Project B');
insert into control.conversations (id, team_id, project_id, owner_id, title) values
  ('{conv_a}','{team_a}','{proj_a}','{u_admin}','d4b-conv');
insert into control.tickets (
  id, team_id, project_id, conversation_id, owner_id, status,
  prompt_storage, prompt_ciphertext, prompt_nonce, prompt_key_version,
  prompt_hash, prompt_expires_at, policy_version, idempotency_key, request_hash
) values
  ('{ticket_inline}','{team_a}','{proj_a}','{conv_a}','{u_admin}','QUEUED',
   'inline', decode('00','hex'), decode('00','hex'), 1,
   'hash-inline', now() + interval '30 days', 'v1', 'd4b-idem-inline', 'req-inline');
insert into control.tickets (
  id, team_id, project_id, conversation_id, owner_id, status,
  prompt_storage, prompt_hash, prompt_expires_at, prompt_purged_at,
  policy_version, idempotency_key, request_hash
) values
  ('{ticket_purged}','{team_a}','{proj_a}','{conv_a}','{u_admin}','QUEUED',
   'purged', 'hash-purged', now() + interval '30 days', now(),
   'v1', 'd4b-idem-purged', 'req-purged');
insert into control.event_stream_cursors (stream_id, next_sequence) values
  ('{ticket_inline}', 1), ('{ticket_purged}', 1)
  on conflict (stream_id) do nothing;
"""
        r = psql(fixture)
        if r.returncode:
            print("fixture failed:", (r.stdout + r.stderr)[-800:], file=sys.stderr)
            return 1

        admin, outsider = _opener(), _opener()
        for op, uid in ((admin, u_admin), (outsider, u_outsider)):
            code, _ = _call(op, args.base_url, "POST", "/api/v1/auth/login",
                            {"email": emails[uid], "password": PASSWORD})
            if code != 200:
                print("FAIL login", code, file=sys.stderr)
                return 1

        conv_path = f"/api/v1/teams/{team_a}/projects/{proj_a}/conversations"
        tickets_path = f"/api/v1/teams/{team_a}/projects/{proj_a}/tickets"
        checks: list[tuple[str, int, bool]] = []

        code, _ = _call(_opener(), args.base_url, "POST", conv_path, {"title": "x"})
        checks.append(("anonymous conversation -> 401", code, code == 401))
        code, _ = _call(admin, args.base_url, "POST", conv_path, {"title": "d4b-created"})
        checks.append(("create conversation -> 201", code, code == 201))
        code, _ = _call(admin, args.base_url, "POST",
                        f"/api/v1/teams/{team_a}/projects/{proj_b}/conversations",
                        {"title": "d4b-wrong-team"})
        checks.append(("project of another team -> 404", code, code == 404))
        code, body = _call(admin, args.base_url, "GET", conv_path)
        checks.append(("conversation list team-scoped", code,
                       code == 200 and all(c["id"] for c in body.get("conversations", []))))
        code, body = _call(admin, args.base_url, "GET", tickets_path)
        checks.append(("ticket list -> 2", code,
                       code == 200 and len(body.get("tickets", [])) == 2))
        code, _ = _call(outsider, args.base_url, "GET",
                        f"/api/v1/teams/{team_a}/tickets/{ticket_inline}")
        checks.append(("other team ticket detail -> 404", code, code == 404))
        code, _ = _call(admin, args.base_url, "POST",
                        f"/api/v1/teams/{team_a}/tickets/{ticket_purged}/transitions",
                        {"to": "DISPATCHING"})
        checks.append(("purged dispatch -> 410", code, code == 410))
        code, _ = _call(admin, args.base_url, "POST",
                        f"/api/v1/teams/{team_a}/tickets/{ticket_inline}/transitions",
                        {"to": "COMPLETED"})
        checks.append(("illegal transition -> 409", code, code == 409))
        code, t1 = _call(admin, args.base_url, "POST",
                         f"/api/v1/teams/{team_a}/tickets/{ticket_inline}/transitions",
                         {"to": "DISPATCHING"})
        checks.append(("QUEUED->DISPATCHING seq=1", code,
                       code == 200 and t1.get("ticket_sequence") == 1))
        code, t2 = _call(admin, args.base_url, "POST",
                         f"/api/v1/teams/{team_a}/tickets/{ticket_inline}/transitions",
                         {"to": "RUNNING"})
        checks.append(("DISPATCHING->RUNNING seq=2", code,
                       code == 200 and t2.get("ticket_sequence") == 2))
        code, detail = _call(admin, args.base_url, "GET",
                             f"/api/v1/teams/{team_a}/tickets/{ticket_inline}")
        seqs = [e["ticket_sequence"] for e in detail.get("events", [])]
        checks.append(("event sequence 1,2 continuous", code, code == 200 and seqs == [1, 2]))

        failed = False
        for label, code, ok in checks:
            print(f"{'PASS' if ok else 'FAIL'}  {label} (got {code})")
            failed |= not ok
        if failed:
            return 1
        print("\n=== D4 batch2 conversations + cursor + state machine PASSED ===")
        return 0
    finally:
        r = psql(CLEANUP_BY_PATTERN)
        print("fixture cleanup:", "OK" if r.returncode == 0 else "FAILED")
        if r.returncode:
            print((r.stdout + r.stderr)[-400:], file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())
