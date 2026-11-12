"""D5-2 设备 WSS 集成负测（真实容器 + 真实 PG）。

覆盖：challenge/hello(Ed25519 PoP)/hello_ack、心跳、伪造签名 4401、未配对设备 4403、
同设备新连接踢旧连接（4001）。fixture 无论成败都在 finally 清理。

依赖：`websockets` 客户端（服务端容器自带，宿主机需临时装）：
    pip install --target output/wsdeps "websockets>=13,<16"
    PYTHONPATH=output/wsdeps python scripts/verify_d5_ws.py
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import secrets
import subprocess
import sys
import uuid

import websockets
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

PREFIX = "d5w-"
ORG_SLUG = "a0a-d5w-verify"
TEAM_SLUG = "d5w-a"
LABEL = f"{PREFIX}laptop"

CLEANUP = """
delete from control.device_credentials where device_id in
  (select id from control.devices where machine_label like 'd5w-%');
delete from control.device_team_grants where device_id in
  (select id from control.devices where machine_label like 'd5w-%');
delete from control.pairing_codes where team_id in
  (select id from control.teams where slug like 'd5w-%');
delete from control.devices where machine_label like 'd5w-%';
delete from control.auth_sessions where user_id in
  (select id from control.users where email like 'a0a-d5w-%@example.com');
delete from control.team_memberships where user_id in
  (select id from control.users where email like 'a0a-d5w-%@example.com');
delete from control.team_memberships where team_id in
  (select id from control.teams where slug like 'd5w-%');
delete from control.users where email like 'a0a-d5w-%@example.com';
delete from control.teams where slug like 'd5w-%';
delete from control.organizations where slug = 'a0a-d5w-verify';
"""


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def b64url_decode(text: str) -> bytes:
    return base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_", validate=True)


def keypair() -> tuple[Ed25519PrivateKey, str]:
    private = Ed25519PrivateKey.generate()
    raw = private.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    return private, b64url(raw)


def hello_frame(private: Ed25519PrivateKey, device_id: str, server_nonce: str) -> dict:
    client_nonce = b64url(secrets.token_bytes(32))
    payload = b64url_decode(server_nonce) + b64url_decode(client_nonce) + uuid.UUID(device_id).bytes
    return {
        "type": "hello",
        "device_id": device_id,
        "client_nonce": client_nonce,
        "signature": b64url(private.sign(payload)),
    }


async def run(ws_url: str, device_id: str, private: Ed25519PrivateKey,
              bad_key: Ed25519PrivateKey) -> list[tuple[str, bool]]:
    checks: list[tuple[str, bool]] = []

    async def connect_and_hello(key: Ed25519PrivateKey, dev: str):
        ws = await websockets.connect(ws_url)
        challenge = json.loads(await ws.recv())
        assert challenge["type"] == "challenge"
        await ws.send(json.dumps(hello_frame(key, dev, challenge["server_nonce"])))
        return ws

    ws1 = await connect_and_hello(private, device_id)
    ack = json.loads(await ws1.recv())
    checks.append(("hello -> hello_ack", ack.get("type") == "hello_ack"))
    checks.append(("ack carries generation/incarnation/capabilities",
                   ack.get("deployment_generation") is not None
                   and bool(ack.get("incarnation_id"))
                   and ack.get("capabilities") == ["heartbeat"]))
    checks.append(("ack heartbeat interval", ack.get("heartbeat_interval") == 20))

    await ws1.send(json.dumps({"type": "heartbeat"}))
    hb = json.loads(await ws1.recv())
    checks.append(("heartbeat -> heartbeat_ack", hb.get("type") == "heartbeat_ack"))

    ws2 = await connect_and_hello(private, device_id)
    ack2 = json.loads(await ws2.recv())
    checks.append(("second connection accepted", ack2.get("type") == "hello_ack"))
    try:
        await asyncio.wait_for(ws1.recv(), timeout=5)
        replaced = False
    except websockets.ConnectionClosed as exc:
        replaced = exc.code == 4001
    checks.append(("old connection closed 4001", replaced))
    await ws2.close()

    async with websockets.connect(ws_url) as ws:
        challenge = json.loads(await ws.recv())
        await ws.send(json.dumps(hello_frame(bad_key, device_id, challenge["server_nonce"])))
        try:
            await asyncio.wait_for(ws.recv(), timeout=5)
            bad_sig = False
        except websockets.ConnectionClosed as exc:
            bad_sig = exc.code == 4401
    checks.append(("forged signature -> 4401", bad_sig))

    async with websockets.connect(ws_url) as ws:
        challenge = json.loads(await ws.recv())
        await ws.send(json.dumps(hello_frame(private, str(uuid.uuid4()), challenge["server_nonce"])))
        try:
            await asyncio.wait_for(ws.recv(), timeout=5)
            unknown = False
        except websockets.ConnectionClosed as exc:
            unknown = exc.code == 4403
    checks.append(("unknown device -> 4403", unknown))
    return checks


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--ws-url", default="ws://127.0.0.1:8090/ws/devices")
    parser.add_argument("--pg-container", default="embedded-ai-coding-postgres-1")
    parser.add_argument("--db", default="control")
    parser.add_argument("--db-user", default="rag")
    args = parser.parse_args()

    def psql(sql: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["docker", "exec", "-i", args.pg_container,
             "psql", "-U", args.db_user, "-d", args.db, "-v", "ON_ERROR_STOP=1"],
            input=sql, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=120,
        )

    org, team, user, device = (str(uuid.uuid4()) for _ in range(4))
    private, public = keypair()
    bad_key, _ = keypair()

    try:
        r = psql(CLEANUP)
        if r.returncode:
            print("pre-clean failed:", (r.stdout + r.stderr)[-400:], file=sys.stderr)
            return 1
        fixture = f"""
insert into control.organizations (id, slug, name)
  values ('{org}','{ORG_SLUG}','D5 WS Verify');
insert into control.teams (id, org_id, slug, name)
  values ('{team}','{org}','{TEAM_SLUG}','D5W Team A');
insert into control.users (id, email, display_name)
  values ('{user}','a0a-d5w-user@example.com','D5W User');
insert into control.team_memberships (team_id, user_id, role)
  values ('{team}','{user}','admin');
insert into control.devices (id, owner_id, machine_label, public_key)
  values ('{device}','{user}','{LABEL}','{public}');
insert into control.device_team_grants (team_id, device_id, granted_by)
  values ('{team}','{device}','{user}');
"""
        r = psql(fixture)
        if r.returncode:
            print("fixture failed:", (r.stdout + r.stderr)[-700:], file=sys.stderr)
            return 1

        if sys.platform == "win32":
            loop = asyncio.SelectorEventLoop()
            try:
                checks = loop.run_until_complete(run(args.ws_url, device, private, bad_key))
            finally:
                loop.close()
        else:
            checks = asyncio.run(run(args.ws_url, device, private, bad_key))

        failed = False
        for label, ok in checks:
            print(f"{'PASS' if ok else 'FAIL'}  {label}")
            failed |= not ok
        if failed:
            return 1
        print("\n=== D5-2 WSS PoP handshake PASSED ===")
        return 0
    finally:
        r = psql(CLEANUP)
        print("fixture cleanup:", "OK" if r.returncode == 0 else "FAILED")
        if r.returncode:
            print((r.stdout + r.stderr)[-400:], file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())
