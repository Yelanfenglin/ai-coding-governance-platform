"""D5-3 派工/claim/ack 集成负测（真实容器 + 真实 PG）。

流程：临时开闸（重建容器注入 INCARNATION + 置 dispatch_enabled=true）→
dispatch/重复 dispatch/补偿 offer/claim/重复 claim/旧 epoch/ack →
关闸验 409 → 恢复。fixture 与闸门状态都在 finally 清理。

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

PASSWORD = "D5Dispatch#2026"
ORG_SLUG = "a0a-d5d-verify"
TEAM_SLUG = "d5d-a"
EMAIL = "a0a-d5d-admin@example.com"
ROOT = Path(__file__).resolve().parents[1]

CLEANUP = """
delete from control.ticket_events where ticket_id in
  (select id from control.tickets where idempotency_key like 'd5d-%');
delete from control.event_stream_cursors where stream_id in
  (select id from control.tickets where idempotency_key like 'd5d-%');
delete from control.assignment_leases where assignment_id in
  (select id from control.assignments where ticket_id in
    (select id from control.tickets where idempotency_key like 'd5d-%'));
delete from control.dispatch_commands where assignment_id in
  (select id from control.assignments where ticket_id in
    (select id from control.tickets where idempotency_key like 'd5d-%'));
delete from control.assignments where ticket_id in
  (select id from control.tickets where idempotency_key like 'd5d-%');
delete from control.domain_events where aggregate_id in
  (select id from control.tickets where idempotency_key like 'd5d-%');
delete from control.tickets where idempotency_key like 'd5d-%';
delete from control.workspace_bindings where workspace_ref like 'd5d-%';
delete from control.conversations where title like 'd5d-%';
delete from control.projects where slug like 'd5d-%';
delete from control.device_credentials where device_id in
  (select id from control.devices where machine_label like 'd5d-%');
delete from control.device_team_grants where device_id in
  (select id from control.devices where machine_label like 'd5d-%');
delete from control.devices where machine_label like 'd5d-%';
delete from control.auth_sessions where user_id in
  (select id from control.users where email like 'a0a-d5d-%@example.com');
delete from control.team_memberships where user_id in
  (select id from control.users where email like 'a0a-d5d-%@example.com');
delete from control.team_memberships where team_id in
  (select id from control.teams where slug like 'd5d-%');
delete from control.users where email like 'a0a-d5d-%@example.com';
delete from control.teams where slug like 'd5d-%';
delete from control.organizations where slug = 'a0a-d5d-verify';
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


def post_json(base: str, path: str, body: dict, cookie: str | None = None) -> tuple[int, dict]:
    import urllib.error
    import urllib.request

    headers = {"Content-Type": "application/json"}
    if cookie:
        headers["Cookie"] = cookie
    headers = apply_csrf(headers, "POST", cookie=cookie)
    req = urllib.request.Request(base + path, data=json.dumps(body).encode(),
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
    project, conv, ticket, binding = (str(uuid.uuid4()) for _ in range(4))
    private = Ed25519PrivateKey.generate()
    public = b64url(private.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw))
    opened = False
    row = ""

    try:
        psql(CLEANUP)
        incarnation = psql("select incarnation_id from control.cluster_meta where id",
                           tuples_only=True).stdout.strip()
        if not incarnation:
            print("cannot read incarnation_id", file=sys.stderr)
            return 1

        # 临时开闸：重建容器注入 expected incarnation，再置 dispatch_enabled=true。
        env = {**os.environ, "CONTROL_EXPECTED_INCARNATION": incarnation}
        r = subprocess.run(["docker", "compose", "up", "-d", "control-api"], cwd=str(ROOT),
                           env=env, capture_output=True, text=True, timeout=180)
        if r.returncode:
            print("compose up failed:", (r.stdout + r.stderr)[-500:], file=sys.stderr)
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
            ["docker", "exec", "-i", "embedded-ai-coding-control-api-1", "python", "-c",
             f"from app.security import hash_password; print(hash_password({PASSWORD!r}))"],
            capture_output=True, text=True, timeout=60)
        phash = h.stdout.strip()
        ciphertext_hex, nonce_hex, key_version = encrypted_prompt_fixture()
        ciphertext_sql = f"decode('{ciphertext_hex}','hex')"
        nonce_sql = f"decode('{nonce_hex}','hex')"
        fixture = f"""
insert into control.organizations (id, slug, name) values ('{org}','{ORG_SLUG}','D5D Verify');
insert into control.teams (id, org_id, slug, name) values ('{team}','{org}','{TEAM_SLUG}','D5D Team');
insert into control.users (id, email, password_hash, display_name)
  values ('{user}','{EMAIL}','{phash}','d5d');
insert into control.team_memberships (team_id, user_id, role) values ('{team}','{user}','admin');
insert into control.projects (id, team_id, owner_id, slug, name)
  values ('{project}','{team}','{user}','d5d-proj','D5D Project');
insert into control.conversations (id, team_id, project_id, owner_id, title)
  values ('{conv}','{team}','{project}','{user}','d5d-conv');
insert into control.tickets (
  id, team_id, project_id, conversation_id, owner_id, status, prompt_storage,
  prompt_ciphertext, prompt_nonce, prompt_key_version, prompt_hash, prompt_expires_at,
  policy_version, idempotency_key, request_hash)
  values ('{ticket}','{team}','{project}','{conv}','{user}','QUEUED','inline',
          {ciphertext_sql}, {nonce_sql}, {key_version}, 'h', now() + interval '30 days',
          'v1','d5d-ticket-1','r1');
insert into control.devices (id, owner_id, machine_label, public_key)
  values ('{device}','{user}','d5d-device','{public}');
insert into control.device_team_grants (team_id, device_id, granted_by)
  values ('{team}','{device}','{user}');
insert into control.workspace_bindings (
  id, device_id, project_id, workspace_ref, workspace_identity_hash)
  values ('{binding}','{device}','{project}','d5d-ws','hash-d5d');
insert into control.event_stream_cursors (stream_id, next_sequence) values ('{ticket}',1);
"""
        r = psql(fixture)
        if r.returncode:
            print("fixture failed:", (r.stdout + r.stderr)[-800:], file=sys.stderr)
            return 1

        import http.cookiejar
        import urllib.request

        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(jar)
        )
        login = urllib.request.Request(
            args.base_url + "/api/v1/auth/login",
            data=json.dumps({"email": EMAIL, "password": PASSWORD}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        with opener.open(login, timeout=10) as resp:
            resp.read()
        cookie = "; ".join(f"{c.name}={c.value}" for c in jar)

        checks: list[tuple[str, bool]] = []
        dispatch_path = f"/api/v1/teams/{team}/tickets/{ticket}/dispatch"
        body = {"device_id": device, "workspace_binding_id": binding}

        code, first = post_json(args.base_url, dispatch_path, body, cookie)
        checks.append(("open gate dispatch -> 201", code == 201 and not first.get("reused")))
        if code != 201:
            print("dispatch failed:", code, first, file=sys.stderr)
            return 1
        assignment_id = first.get("assignment_id")

        code, again = post_json(args.base_url, dispatch_path, body, cookie)
        checks.append(("repeat dispatch reuses attempt", code == 200
                       and again.get("reused") is True
                       and again.get("assignment_id") == assignment_id))

        async def ws_flow():
            out: list[tuple[str, bool]] = []
            async with websockets.connect(args.ws_url) as ws:
                challenge = json.loads(await ws.recv())
                await ws.send(json.dumps(hello_frame(private, device, challenge["server_nonce"])))
                ack = json.loads(await ws.recv())
                out.append(("hello_ack", ack.get("type") == "hello_ack"))
                offer = json.loads(await ws.recv())
                out.append(("reconnect compensation resends offer",
                            offer.get("type") == "offer"
                            and offer.get("assignment_id") == assignment_id
                            and offer.get("lease_epoch") == 1))

                await ws.send(json.dumps({"type": "claim", "assignment_id": assignment_id,
                                          "lease_epoch": 0}))
                stale = json.loads(await ws.recv())
                out.append(("stale epoch -> 409", stale.get("code") == 409))

                await ws.send(json.dumps({"type": "claim", "assignment_id": assignment_id,
                                          "lease_epoch": 1}))
                claimed = json.loads(await ws.recv())
                out.append(("claim -> claim_ack", claimed.get("type") == "claim_ack"
                            and claimed.get("already") is False))

                await ws.send(json.dumps({"type": "claim", "assignment_id": assignment_id,
                                          "lease_epoch": 1}))
                repeat = json.loads(await ws.recv())
                out.append(("repeat claim returns existing", repeat.get("type") == "claim_ack"
                            and repeat.get("already") is True))

                await ws.send(json.dumps({"type": "ack", "assignment_id": assignment_id,
                                          "lease_epoch": 1, "events": [
                                              {"event_id": str(uuid.uuid4()), "sequence": 1,
                                               "type": "daemon.step", "payload": {"n": 1}},
                                              {"event_id": str(uuid.uuid4()), "sequence": 2,
                                               "type": "daemon.step", "payload": {"n": 2}},
                                          ]}))
                acked = json.loads(await ws.recv())
                seqs = acked.get("ticket_sequences") or []
                out.append(("ack assigns consecutive ticket_sequence", acked.get("type") == "ack_ack"
                            and len(seqs) == 2 and seqs[1] == seqs[0] + 1))
            return out

        if sys.platform == "win32":
            loop = asyncio.SelectorEventLoop()
            try:
                checks.extend(loop.run_until_complete(ws_flow()))
            finally:
                loop.close()
        else:
            checks.extend(asyncio.run(ws_flow()))

        row = psql(
            f"select a.state, "
            f"  (select count(*) from control.assignment_leases l "
            f"    where l.assignment_id = a.id and l.lease_kind='execution'), "
            f"  (select count(*) from control.dispatch_commands c "
            f"    where c.assignment_id = a.id and c.state='acked'), "
            f"  (select count(*) from control.ticket_events e "
            f"    where e.ticket_id = a.ticket_id and e.source_sequence is not null) "
            f"from control.assignments a where a.id = '{assignment_id}'",
            tuples_only=True,
        ).stdout.strip()
        checks.append(("claim created exactly one execution lease", row.split("|")[:3]
                       == ["CLAIMED", "1", "1"]))
        checks.append(("daemon events persisted with source_sequence",
                       row.split("|")[-1] == "2"))

        psql("update control.cluster_meta set dispatch_enabled = false where id;")
        code, blocked = post_json(args.base_url, dispatch_path, body, cookie)
        checks.append(("closed gate dispatch -> 409 dispatch_blocked",
                       code == 409 and (blocked.get("detail") or {}).get("code")
                       == "dispatch_blocked"))

        failed = False
        for label, ok in checks:
            print(f"{'PASS' if ok else 'FAIL'}  {label}")
            failed |= not ok
        if failed:
            print("observed:", row, file=sys.stderr)
            return 1
        print("\n=== D5-3 dispatch/claim/ack PASSED ===")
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
