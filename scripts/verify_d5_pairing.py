"""D5-1 设备配对集成负测（真实容器 + 真实 PG）。

覆盖：一次性码、TTL 过期、明文只返回一次（库里存哈希）、跨团队撤销 404、
撤销时设备/凭据/团队授权一起失效。fixture 无论成败都在 finally 清理。

用法：python scripts/verify_d5_pairing.py
"""

from __future__ import annotations

import argparse
import hashlib
import http.cookiejar
import json
import subprocess
import sys
import urllib.error
import urllib.request
import uuid

from control_e2e import apply_csrf

PASSWORD = "D5Pairing#2026"
ORG_SLUG = "a0a-d5p-verify"
TEAM_SLUGS = ("d5p-a", "d5p-b")
EMAIL_PREFIX = "a0a-d5p-"
LABEL_PREFIX = "d5p-"

CLEANUP = """
delete from control.device_credentials where device_id in
  (select id from control.devices where machine_label like 'd5p-%');
delete from control.device_team_grants where device_id in
  (select id from control.devices where machine_label like 'd5p-%');
delete from control.pairing_codes where team_id in
  (select id from control.teams where slug like 'd5p-%');
delete from control.devices where machine_label like 'd5p-%';
delete from control.auth_sessions where user_id in
  (select id from control.users where email like 'a0a-d5p-%@example.com');
delete from control.team_memberships where user_id in
  (select id from control.users where email like 'a0a-d5p-%@example.com');
delete from control.team_memberships where team_id in
  (select id from control.teams where slug like 'd5p-%');
delete from control.users where email like 'a0a-d5p-%@example.com';
delete from control.teams where slug like 'd5p-%';
delete from control.organizations where slug = 'a0a-d5p-verify';
"""


def _dexec(container: str, args: list[str], sql: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", "exec", "-i", container, *args], input=sql,
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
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

    def psql(sql: str, *, tuples_only: bool = False) -> subprocess.CompletedProcess:
        cmd = ["psql", "-U", args.db_user, "-d", args.db, "-v", "ON_ERROR_STOP=1"]
        if tuples_only:
            cmd.append("-At")
        return _dexec(args.pg_container, cmd, sql)

    org, team_a, team_b = (str(uuid.uuid4()) for _ in range(3))
    u_admin, u_outsider = str(uuid.uuid4()), str(uuid.uuid4())
    emails = {
        u_admin: f"{EMAIL_PREFIX}admin@example.com",
        u_outsider: f"{EMAIL_PREFIX}outsider@example.com",
    }
    expired_code = "expired-pairing-code-0123456789abcdef"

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
  values ('{org}','{ORG_SLUG}','D5 Pairing Verify');
insert into control.teams (id, org_id, slug, name) values
  ('{team_a}','{org}','{TEAM_SLUGS[0]}','D5P Team A'),
  ('{team_b}','{org}','{TEAM_SLUGS[1]}','D5P Team B');
insert into control.users (id, email, password_hash, display_name) values
  {users};
insert into control.team_memberships (team_id, user_id, role) values
  ('{team_a}','{u_admin}','admin'), ('{team_b}','{u_outsider}','admin');
insert into control.pairing_codes (team_id, created_by, code_hash, expires_at, created_at)
  values ('{team_a}','{u_admin}','{hashlib.sha256(expired_code.encode()).hexdigest()}',
          now() - interval '1 minute', now() - interval '2 minutes');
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

        codes_path = f"/api/v1/teams/{team_a}/devices/pairing-codes"
        checks: list[tuple[str, int, bool]] = []

        code, _ = _call(_opener(), args.base_url, "POST", codes_path, {})
        checks.append(("anonymous create code -> 401", code, code == 401))
        code, _ = _call(outsider, args.base_url, "POST", codes_path, {})
        checks.append(("other team admin create code -> 404", code, code == 404))

        code, created = _call(admin, args.base_url, "POST", codes_path, {"ttl_minutes": 5})
        pairing_code = created.get("code")
        checks.append(("admin create code -> 201", code, code == 201 and bool(pairing_code)))

        stored = psql(
            "select code_hash from control.pairing_codes "
            f"where team_id = '{team_a}' and code_hash = "
            f"'{hashlib.sha256(str(pairing_code).encode()).hexdigest()}'",
            tuples_only=True,
        ).stdout.strip()
        checks.append(("db stores hash, not plaintext", 0,
                       bool(stored) and stored != pairing_code))

        code, paired = _call(_opener(), args.base_url, "POST", "/api/v1/devices/pair",
                             {"code": pairing_code, "machine_label": f"{LABEL_PREFIX}laptop",
                              "public_key": "ed25519:test-public-key"})
        device_id = paired.get("device_id")
        checks.append(("pair with code -> 201", code,
                       code == 201 and bool(device_id) and bool(paired.get("credential"))))

        code, _ = _call(_opener(), args.base_url, "POST", "/api/v1/devices/pair",
                        {"code": pairing_code, "machine_label": f"{LABEL_PREFIX}replay",
                         "public_key": "ed25519:test-public-key"})
        checks.append(("same code replay -> 401", code, code == 401))

        code, _ = _call(_opener(), args.base_url, "POST", "/api/v1/devices/pair",
                        {"code": expired_code, "machine_label": f"{LABEL_PREFIX}expired",
                         "public_key": "ed25519:test-public-key"})
        checks.append(("expired code -> 401", code, code == 401))

        code, _ = _call(outsider, args.base_url, "DELETE",
                        f"/api/v1/teams/{team_a}/devices/{device_id}")
        checks.append(("other team revoke -> 404", code, code == 404))

        code, revoked = _call(admin, args.base_url, "DELETE",
                              f"/api/v1/teams/{team_a}/devices/{device_id}")
        checks.append(("admin revoke -> 200", code,
                       code == 200 and revoked.get("status") == "revoked"))

        state = psql(
            "select d.status, "
            "       (select count(*) from control.device_credentials c "
            "         where c.device_id = d.id and c.revoked_at is not null), "
            "       (select count(*) from control.device_team_grants g "
            "         where g.device_id = d.id and g.team_id = "
            f"         '{team_a}' and g.status = 'revoked') "
            f"from control.devices d where d.id = '{device_id}'",
            tuples_only=True,
        ).stdout.strip()
        checks.append(("device+credential+grant all revoked", 0,
                       state == "revoked|1|1"))

        failed = False
        for label, code, ok in checks:
            print(f"{'PASS' if ok else 'FAIL'}  {label} (got {code})")
            failed |= not ok
        if failed:
            print("db state:", state, file=sys.stderr)
            return 1
        print("\n=== D5-1 pairing code flow PASSED ===")
        return 0
    finally:
        r = psql(CLEANUP)
        print("fixture cleanup:", "OK" if r.returncode == 0 else "FAILED")
        if r.returncode:
            print((r.stdout + r.stderr)[-400:], file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())
