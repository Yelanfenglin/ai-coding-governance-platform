"""D5-4 第二批集成负测：cancel + cancel_ack + 租约过期对账。

流程：开闸 → 未派工直接取消 → OFFERED 取消（不发命令）→ claim 后 cancel（发命令 +
cancel_ack 收口）→ execution lease 过期由 reconcile worker 置 INTERRUPTED。

依赖：websockets 客户端（同 verify_d5_ws.py）。
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import secrets
import subprocess
import sys
import time
import uuid
from pathlib import Path

import websockets
from control_e2e import apply_csrf, encrypted_prompt_fixture
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

PASSWORD = "D5Cancel#2026"
ORG_SLUG = "a0a-d5c-verify"
TEAM_SLUG = "d5c-a"
EMAIL = "a0a-d5c-admin@example.com"
ROOT = Path(__file__).resolve().parents[1]

CLEANUP = """
delete from control.ticket_events where ticket_id in
  (select id from control.tickets where idempotency_key like 'd5c-%');
delete from control.event_stream_cursors where stream_id in
  (select id from control.tickets where idempotency_key like 'd5c-%');
delete from control.assignment_leases where assignment_id in
  (select id from control.assignments where ticket_id in
    (select id from control.tickets where idempotency_key like 'd5c-%'));
delete from control.dispatch_commands where assignment_id in
  (select id from control.assignments where ticket_id in
    (select id from control.tickets where idempotency_key like 'd5c-%'));
delete from control.assignments where ticket_id in
  (select id from control.tickets where idempotency_key like 'd5c-%');
delete from control.domain_events where aggregate_id in
  (select id from control.tickets where idempotency_key like 'd5c-%');
delete from control.tickets where idempotency_key like 'd5c-%';
delete from control.workspace_bindings where workspace_ref like 'd5c-%';
delete from control.conversations where title like 'd5c-%';
delete from control.projects where slug like 'd5c-%';
delete from control.device_credentials where device_id in
  (select id from control.devices where machine_label like 'd5c-%');
delete from control.device_team_grants where device_id in
  (select id from control.devices where machine_label like 'd5c-%');
delete from control.devices where machine_label like 'd5c-%';
delete from control.auth_sessions where user_id in
  (select id from control.users where email like 'a0a-d5c-%@example.com');
delete from control.team_memberships where user_id in
  (select id from control.users where email like 'a0a-d5c-%@example.com');
delete from control.team_memberships where team_id in
  (select id from control.teams where slug like 'd5c-%');
delete from control.users where email like 'a0a-d5c-%@example.com';
delete from control.teams where slug like 'd5c-%';
delete from control.organizations where slug = 'a0a-d5c-verify';
"""


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def b64url_decode(text: str) -> bytes:
    return base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_", validate=True)


def hello_frame(private: Ed25519PrivateKey, device_id: str, nonce: str) -> dict:
    client_nonce = b64url(secrets.token_bytes(32))
    payload = b64url_decode(nonce) + b64url_decode(client_nonce) + uuid.UUID(device_id).bytes
    return {"type": "hello", "device_id": device_id, "client_nonce": client_nonce,
            "signature": b64url(private.sign(payload))}


def post_json(base: str, path: str, body: dict, cookie: str) -> tuple[int, dict]:
    import urllib.error
    import urllib.request

    headers = apply_csrf(
        {"Content-Type": "application/json", "Cookie": cookie}, "POST", cookie=cookie
    )
    req = urllib.request.Request(
        base + path, data=json.dumps(body).encode(),
        headers=headers, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=10) as response:
            return response.status, json.loads(response.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode() or "{}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8090")
    parser.add_argument("--ws-url", default="ws://127.0.0.1:8090/ws/devices")
    parser.add_argument("--pg-container", default="embedded-ai-coding-postgres-1")
    parser.add_argument("--api-container", default="embedded-ai-coding-control-api-1")
    parser.add_argument("--db", default="control")
    parser.add_argument("--db-user", default="rag")
    args = parser.parse_args()

    def psql(sql: str, *, tuples_only: bool = False) -> subprocess.CompletedProcess:
        cmd = ["docker", "exec", "-i", args.pg_container,
               "psql", "-U", args.db_user, "-d", args.db, "-v", "ON_ERROR_STOP=1"]
        if tuples_only:
            cmd.append("-At")
        return subprocess.run(cmd, input=sql, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=120)

    org, team, user, device = (str(uuid.uuid4()) for _ in range(4))
    project, conv, binding = (str(uuid.uuid4()) for _ in range(3))
    t_queued, t_offered, t_claimed, t_expired = (str(uuid.uuid4()) for _ in range(4))
    private = Ed25519PrivateKey.generate()
    public = b64url(private.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw))
    opened = False

    try:
        psql(CLEANUP)
        incarnation = psql("select incarnation_id from control.cluster_meta where id",
                           tuples_only=True).stdout.strip()
        env = {**os.environ, "CONTROL_EXPECTED_INCARNATION": incarnation}
        r = subprocess.run(["docker", "compose", "up", "-d", "control-api"], cwd=str(ROOT),
                           env=env, capture_output=True, text=True, timeout=180)
        if r.returncode:
            print("compose up failed:", (r.stdout + r.stderr)[-400:], file=sys.stderr)
            return 1
        for _ in range(30):
            st = subprocess.run(
                ["docker", "inspect", "-f", "{{.State.Health.Status}}",
                 "embedded-ai-coding-control-api-1"],
                capture_output=True, text=True).stdout.strip()
            if st == "healthy":
                break
            time.sleep(2)
        psql("update control.cluster_meta set dispatch_enabled = true where id;")
        opened = True

        h = subprocess.run(
            ["docker", "exec", "-i", args.api_container, "python", "-c",
             f"from app.security import hash_password; print(hash_password({PASSWORD!r}))"],
            capture_output=True, text=True, timeout=60)
        phash = h.stdout.strip()
        ciphertext_hex, nonce_hex, key_version = encrypted_prompt_fixture(
            api_container=args.api_container
        )
        ciphertext_sql = f"decode('{ciphertext_hex}','hex')"
        nonce_sql = f"decode('{nonce_hex}','hex')"
        fixture = f"""
insert into control.organizations (id, slug, name) values ('{org}','{ORG_SLUG}','D5C Verify');
insert into control.teams (id, org_id, slug, name) values ('{team}','{org}','{TEAM_SLUG}','D5C Team');
insert into control.users (id, email, password_hash, display_name)
  values ('{user}','{EMAIL}','{phash}','d5c');
insert into control.team_memberships (team_id, user_id, role) values ('{team}','{user}','admin');
insert into control.projects (id, team_id, owner_id, slug, name)
  values ('{project}','{team}','{user}','d5c-proj','D5C Project');
insert into control.conversations (id, team_id, project_id, owner_id, title)
  values ('{conv}','{team}','{project}','{user}','d5c-conv');
insert into control.tickets (
  id, team_id, project_id, conversation_id, owner_id, status, prompt_storage,
  prompt_ciphertext, prompt_nonce, prompt_key_version, prompt_hash, prompt_expires_at,
  policy_version, idempotency_key, request_hash)
  values
   ('{t_queued}','{team}','{project}','{conv}','{user}','QUEUED','inline',
    {ciphertext_sql}, {nonce_sql}, {key_version}, 'h1', now() + interval '30 days',
    'v1','d5c-t1','r1'),
   ('{t_offered}','{team}','{project}','{conv}','{user}','QUEUED','inline',
    {ciphertext_sql}, {nonce_sql}, {key_version}, 'h2', now() + interval '30 days',
    'v1','d5c-t2','r2'),
   ('{t_claimed}','{team}','{project}','{conv}','{user}','QUEUED','inline',
    {ciphertext_sql}, {nonce_sql}, {key_version}, 'h3', now() + interval '30 days',
    'v1','d5c-t3','r3'),
   ('{t_expired}','{team}','{project}','{conv}','{user}','QUEUED','inline',
    {ciphertext_sql}, {nonce_sql}, {key_version}, 'h4', now() + interval '30 days',
    'v1','d5c-t4','r4');
insert into control.devices (id, owner_id, machine_label, public_key)
  values ('{device}','{user}','d5c-device','{public}');
insert into control.device_team_grants (team_id, device_id, granted_by)
  values ('{team}','{device}','{user}');
insert into control.workspace_bindings (
  id, device_id, project_id, workspace_ref, workspace_identity_hash)
  values ('{binding}','{device}','{project}','d5c-ws','hash-d5c');
insert into control.event_stream_cursors (stream_id, next_sequence)
  values ('{t_queued}',1), ('{t_offered}',1), ('{t_claimed}',1), ('{t_expired}',1);
"""
        r = psql(fixture)
        if r.returncode:
            print("fixture failed:", (r.stdout + r.stderr)[-800:], file=sys.stderr)
            return 1

        import http.cookiejar
        import urllib.request

        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(jar))
        login = urllib.request.Request(
            args.base_url + "/api/v1/auth/login",
            data=json.dumps({"email": EMAIL, "password": PASSWORD}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        with opener.open(login, timeout=10) as resp:
            resp.read()
        cookie = "; ".join(f"{c.name}={c.value}" for c in jar)

        checks: list[tuple[str, bool]] = []

        def dispatch(ticket: str) -> tuple[int, dict]:
            return post_json(args.base_url, f"/api/v1/teams/{team}/tickets/{ticket}/dispatch",
                             {"device_id": device, "workspace_binding_id": binding}, cookie)

        def cancel(ticket: str) -> tuple[int, dict]:
            return post_json(args.base_url, f"/api/v1/teams/{team}/tickets/{ticket}/cancel",
                             {"reason": "verify"}, cookie)

        code, body = cancel(t_queued)
        checks.append(("cancel queued -> CANCELLED", code == 200 and body.get("cancelled") is True))

        code, dispatched = dispatch(t_offered)
        code, body = cancel(t_offered)
        checks.append(("cancel OFFERED -> no command, CANCELLED", code == 200
                       and body.get("cancelled") is True and body.get("command") is None))

        code, dispatched = dispatch(t_claimed)
        claimed_assignment = dispatched.get("assignment_id")

        async def ws_claim_cancel():
            out: list[tuple[str, bool]] = []
            async with websockets.connect(args.ws_url) as ws:
                challenge = json.loads(await ws.recv())
                await ws.send(json.dumps(hello_frame(private, device, challenge["server_nonce"])))
                await ws.recv()
                offer = json.loads(await ws.recv())
                out.append(("offer for claimed ticket",
                            offer.get("assignment_id") == claimed_assignment))
                await ws.send(json.dumps({"type": "claim", "assignment_id": claimed_assignment,
                                          "lease_epoch": 1}))
                claim_ack = json.loads(await ws.recv())
                out.append(("claim ok", claim_ack.get("type") == "claim_ack"))

                code_c, body_c = cancel(t_claimed)
                out.append(("cancel while running -> CANCELLING",
                            code_c == 200 and body_c.get("ticket_status") == "CANCELLING"
                            and body_c.get("command") == "cancel"))

                await ws.send(json.dumps({"type": "cancel_ack",
                                          "assignment_id": claimed_assignment,
                                          "lease_epoch": 1}))
                # HTTP cancel 会同时推送 cancel.request；跳过它，等待真正的 ack/error。
                while True:
                    final = json.loads(await ws.recv())
                    if final.get("type") in ("cancel_ack", "error"):
                        break
                if final.get("type") != "cancel_ack":
                    print("cancel_ack response:", final, file=sys.stderr)
                out.append(("cancel_ack finalises", final.get("type") == "cancel_ack"))
            return out

        if sys.platform == "win32":
            loop = asyncio.SelectorEventLoop()
            try:
                checks.extend(loop.run_until_complete(ws_claim_cancel()))
            finally:
                loop.close()
        else:
            checks.extend(asyncio.run(ws_claim_cancel()))

        state = psql(
            f"select t.status, a.state from control.tickets t "
            f"join control.assignments a on a.ticket_id = t.id "
            f"where t.id = '{t_claimed}'", tuples_only=True).stdout.strip()
        checks.append(("claimed ticket ends CANCELLED/CANCELLED", state == "CANCELLED|CANCELLED"))

        # 租约过期对账
        code, dispatched = dispatch(t_expired)
        expired_assignment = dispatched.get("assignment_id")
        psql(f"update control.assignments set state='CLAIMED', claimed_at=now() "
             f"where id='{expired_assignment}';")
        psql("insert into control.assignment_leases "
             "(assignment_id, lease_kind, owner, lease_epoch, expires_at) "
             f"values ('{expired_assignment}','execution','{device}',1, now() - interval '1 minute') "
             "on conflict (assignment_id, lease_kind) do update set expires_at = excluded.expires_at;")
        rec = subprocess.run(
            ["docker", "exec", "-i", args.api_container, "python", "-m", "app.reconcile", "--once"],
            capture_output=True, text=True, timeout=90)
        checks.append(("reconcile runs", rec.returncode == 0
                       and "'interrupted': 1" in (rec.stdout or "")))
        state = psql(
            f"select t.status, a.state from control.tickets t "
            f"join control.assignments a on a.ticket_id = t.id "
            f"where t.id = '{t_expired}'", tuples_only=True).stdout.strip()
        checks.append(("expired lease -> INTERRUPTED", state == "INTERRUPTED|INTERRUPTED"))

        failed = False
        for label, ok in checks:
            print(f"{'PASS' if ok else 'FAIL'}  {label}")
            failed |= not ok
        if failed:
            print("final state:", state, file=sys.stderr)
            return 1
        print("\n=== D5-4 cancel + cancel_ack + lease reconcile PASSED ===")
        return 0
    finally:
        if opened:
            psql("update control.cluster_meta set dispatch_enabled = false where id;")
        r = psql(CLEANUP)
        print("fixture cleanup:", "OK" if r.returncode == 0 else "FAILED")
        if r.returncode:
            print((r.stdout + r.stderr)[-400:], file=sys.stderr)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    finally:
        try:
            from e2e_env import restore_environment

            restore_environment()
        except Exception as exc:  # noqa: BLE001 - 清理失败不能掩盖测试结论
            print(f"environment restore failed: {exc}", file=sys.stderr)
