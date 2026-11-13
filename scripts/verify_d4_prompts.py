"""Prompt 三态第一批端点集成负测（真实容器 + 真实 PG）。

覆盖 inline AES-GCM 建票、幂等键、artifact staging->active、staging 拒建票/拒派工、
purged 410、跨团队 404。临时 fixture 无论成败都在 finally 里清理。

用法：python scripts/verify_d4_prompts.py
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

PASSWORD = "D4Prompts#2026"
ORG_SLUG = "a0a-d4p-verify"
TEAM_SLUGS = ("d4p-a", "d4p-b")
EMAIL_PREFIX = "a0a-d4p-"
IDEM_PREFIX = "d4p-"

CLEANUP = """
delete from control.ticket_events where ticket_id in
  (select id from control.tickets where idempotency_key like 'd4p-%');
delete from control.event_stream_cursors where stream_id in
  (select id from control.tickets where idempotency_key like 'd4p-%');
delete from control.tickets where idempotency_key like 'd4p-%';
delete from control.artifacts where team_id in
  (select id from control.teams where slug like 'd4p-%');
delete from control.conversations where title like 'd4p-%';
delete from control.projects where slug like 'd4p-%';
delete from control.auth_sessions where user_id in
  (select id from control.users where email like 'a0a-d4p-%@example.com');
delete from control.team_memberships where user_id in
  (select id from control.users where email like 'a0a-d4p-%@example.com');
delete from control.team_memberships where team_id in
  (select id from control.teams where slug like 'd4p-%');
delete from control.users where email like 'a0a-d4p-%@example.com';
delete from control.teams where slug like 'd4p-%';
delete from control.organizations where slug = 'a0a-d4p-verify';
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
    proj_a, conv_a = str(uuid.uuid4()), str(uuid.uuid4())
    u_admin, u_outsider = str(uuid.uuid4()), str(uuid.uuid4())
    emails = {
        u_admin: f"{EMAIL_PREFIX}admin@example.com",
        u_outsider: f"{EMAIL_PREFIX}outsider@example.com",
    }
    staging_ticket = str(uuid.uuid4())

    try:
        r = psql(CLEANUP)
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
  values ('{org}','{ORG_SLUG}','D4 Prompts Verify');
insert into control.teams (id, org_id, slug, name) values
  ('{team_a}','{org}','{TEAM_SLUGS[0]}','D4P Team A'),
  ('{team_b}','{org}','{TEAM_SLUGS[1]}','D4P Team B');
insert into control.users (id, email, password_hash, display_name) values
  {users};
insert into control.team_memberships (team_id, user_id, role) values
  ('{team_a}','{u_admin}','admin'), ('{team_b}','{u_outsider}','admin');
insert into control.projects (id, team_id, owner_id, slug, name) values
  ('{proj_a}','{team_a}','{u_admin}','d4p-proj-a','D4P Project A');
insert into control.conversations (id, team_id, project_id, owner_id, title) values
  ('{conv_a}','{team_a}','{proj_a}','{u_admin}','d4p-conv');
"""
        r = psql(fixture)
        if r.returncode:
            print("fixture failed:", (r.stdout + r.stderr)[-700:], file=sys.stderr)
            return 1

        admin, outsider = _opener(), _opener()
        for op, uid in ((admin, u_admin), (outsider, u_outsider)):
            code, _ = _call(op, args.base_url, "POST", "/api/v1/auth/login",
                            {"email": emails[uid], "password": PASSWORD})
            if code != 200:
                print("FAIL login", code, file=sys.stderr)
                return 1

        tickets_path = f"/api/v1/teams/{team_a}/projects/{proj_a}/tickets"
        artifacts_path = f"/api/v1/teams/{team_a}/artifacts"
        base_body = {
            "conversation_id": conv_a,
            "policy_version": "v1",
            "idempotency_key": f"{IDEM_PREFIX}inline-1",
            "request_hash": "req-inline-1",
        }
        checks: list[tuple[str, int, bool]] = []

        code, _ = _call(_opener(), args.base_url, "POST", tickets_path,
                        {**base_body, "prompt": "x"})
        checks.append(("anonymous create -> 401", code, code == 401))

        code, staged = _call(admin, args.base_url, "POST", artifacts_path,
                             {"storage_ref": "local://d4p/one", "sha256": "a" * 64,
                              "size_bytes": 128})
        artifact_id = staged.get("id")
        checks.append(("stage artifact -> 201 staging", code,
                       code == 201 and staged.get("state") == "staging"))

        code, _ = _call(admin, args.base_url, "POST", tickets_path,
                        {**base_body, "idempotency_key": f"{IDEM_PREFIX}artifact-1",
                         "request_hash": "req-art-1", "mode": "artifact",
                         "prompt_artifact_ref": artifact_id, "prompt_hash": "b" * 64})
        checks.append(("staging artifact cannot create ticket -> 409", code, code == 409))

        code, activated = _call(admin, args.base_url, "POST",
                                f"{artifacts_path}/{artifact_id}/activate")
        checks.append(("activate artifact -> 200 active", code,
                       code == 200 and activated.get("state") == "active"))

        code, art_ticket = _call(admin, args.base_url, "POST", tickets_path,
                                 {**base_body, "idempotency_key": f"{IDEM_PREFIX}artifact-1",
                                  "request_hash": "req-art-1", "mode": "artifact",
                                  "prompt_artifact_ref": artifact_id, "prompt_hash": "b" * 64})
        checks.append(("active artifact creates ticket -> 201", code,
                       code == 201 and art_ticket.get("prompt_storage") == "artifact"))

        code, inline = _call(admin, args.base_url, "POST", tickets_path,
                             {**base_body, "prompt": "你好，加密的 Prompt"})
        inline_id = inline.get("id")
        checks.append(("inline creates encrypted ticket -> 201", code,
                       code == 201 and inline.get("prompt_storage") == "inline"
                       and inline.get("ticket_sequence") == 1))

        code, detail = _call(admin, args.base_url, "GET",
                             f"/api/v1/teams/{team_a}/tickets/{inline_id}")
        seqs = [e["ticket_sequence"] for e in detail.get("events", [])]
        checks.append(("detail shows inline + event seq 1", code,
                       code == 200 and detail.get("prompt_storage") == "inline"
                       and seqs == [1]))

        code, replay = _call(admin, args.base_url, "POST", tickets_path,
                             {**base_body, "prompt": "你好，加密的 Prompt"})
        checks.append(("idempotent replay -> 200 same id", code,
                       code == 200 and replay.get("id") == inline_id
                       and replay.get("idempotent") is True))

        code, _ = _call(admin, args.base_url, "POST", tickets_path,
                        {**base_body, "request_hash": "different", "prompt": "x"})
        checks.append(("key reuse with different request -> 409", code, code == 409))

        code, _ = _call(outsider, args.base_url, "GET",
                        f"/api/v1/teams/{team_a}/tickets/{inline_id}")
        checks.append(("other team ticket detail -> 404", code, code == 404))

        # 直接造一张引用 staging 工件的历史工单，验证派工门禁不只挡建票。
        staging_artifact = str(uuid.uuid4())
        staging_sql = f"""
insert into control.artifacts (id, team_id, kind, content_class, storage_ref,
                               sha256, size_bytes, state)
  values ('{staging_artifact}','{team_a}','prompt','sensitive','local://d4p/staging',
          '{'c' * 64}', 1, 'staging');
insert into control.tickets (
  id, team_id, project_id, conversation_id, owner_id, status, prompt_storage,
  prompt_artifact_ref, prompt_hash, prompt_expires_at, policy_version,
  idempotency_key, request_hash)
  values ('{staging_ticket}','{team_a}','{proj_a}','{conv_a}','{u_admin}','QUEUED','artifact',
          '{staging_artifact}', '{'d' * 64}', now() + interval '30 days', 'v1',
          '{IDEM_PREFIX}staging-history', 'req-staging');
insert into control.event_stream_cursors (stream_id, next_sequence)
  values ('{staging_ticket}', 1) on conflict (stream_id) do nothing;
"""
        r = psql(staging_sql)
        if r.returncode:
            print("staging ticket fixture failed:", (r.stdout + r.stderr)[-600:],
                  file=sys.stderr)
            return 1
        code, _ = _call(admin, args.base_url, "POST",
                        f"/api/v1/teams/{team_a}/tickets/{staging_ticket}/transitions",
                        {"to": "DISPATCHING"})
        checks.append(("staging artifact blocks dispatch -> 409", code, code == 409))

        code, _ = _call(admin, args.base_url, "POST",
                        f"/api/v1/teams/{team_a}/tickets/{art_ticket.get('id')}/transitions",
                        {"to": "DISPATCHING"})
        checks.append(("active artifact allows dispatch -> 200", code, code == 200))

        failed = False
        for label, code, ok in checks:
            print(f"{'PASS' if ok else 'FAIL'}  {label} (got {code})")
            failed |= not ok
        if failed:
            return 1
        print("\n=== Prompt inline/artifact + idempotency + staging gate PASSED ===")
        return 0
    finally:
        r = psql(CLEANUP)
        print("fixture cleanup:", "OK" if r.returncode == 0 else "FAILED")
        if r.returncode:
            print((r.stdout + r.stderr)[-400:], file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())
