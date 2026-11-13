"""D6 工件上传「真实容器」负测（只用镜像，禁止 docker cp 热修）。

用 PoP 认证的 WSS 连接向真实 control-api 发送恶意 artifact.upload 帧：
  1. 穿越 kind            -> error(4400) 且带 assignment_id，卷/DB 均无写入
  2. 声明大小撒谎         -> error(400) 且带 assignment_id，卷/DB 均无写入
  3. 合法上传作为对照     -> artifact_ack，卷/DB 各有 1 条
  4. 失败帧必须带 assignment_id（否则 daemon 的 future 会挂到 30s 超时）

运行（agent-runtime venv，含 websockets/cryptography）：
    PYTHONPATH=apps/agent-runtime apps/agent-runtime/.venv/Scripts/python.exe \
        scripts/verify_d6_artifact_negatives.py
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

import websockets
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from verify_d6_e2e import CLEANUP as _E2E_CLEANUP
from verify_d6_e2e import b64url, post_json

PASSWORD = "D6N#2026"
ORG_SLUG = "a0a-d6n-verify"
TEAM_SLUG = "d6n-a"
EMAIL = "a0a-d6n-admin@example.com"
ROOT = Path(__file__).resolve().parents[1]
CLEANUP = _E2E_CLEANUP.replace("d6e", "d6n")


def psql_run(container: str, db: str, user: str, sql: str, *, tuples: bool = False) -> str:
    cmd = ["docker", "exec", "-i", container, "psql", "-U", user, "-d", db,
           "-v", "ON_ERROR_STOP=1"]
    if tuples:
        cmd.append("-At")
    result = subprocess.run(cmd, input=sql, capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=120)
    if result.returncode:
        raise RuntimeError(f"psql failed: {(result.stdout + result.stderr)[-500:]}")
    return result.stdout.strip()


def volume_count(container: str) -> int:
    result = subprocess.run(
        ["docker", "exec", container, "sh", "-c",
         "ls -1 /data/artifacts/*.diff 2>/dev/null | wc -l"],
        capture_output=True, text=True, timeout=60)
    return int(result.stdout.strip() or "0")


def artifact_rows(container: str, db: str, user: str, ticket: str) -> int:
    return int(psql_run(
        container, db, user,
        f"select count(*) from control.artifacts where ticket_id = '{ticket}'", tuples=True
    ) or "0")


async def request_frame(ws, payload: dict, assignment_id: str,
                        timeout: float = 12.0) -> dict:
    """发帧并等待同 assignment_id 的响应；跳过 offer 等无关推送。

    失败帧若缺 assignment_id 就会一直等不到 —— 这正是要抓的回归。
    """
    await ws.send(json.dumps(payload))
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        remaining = max(0.1, deadline - time.monotonic())
        raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
        frame = json.loads(raw)
        if (frame.get("type") in ("error", "artifact_ack", "claim_ack")
                and frame.get("assignment_id") == assignment_id):
            return frame
    raise TimeoutError(f"no matching reply for {payload['type']}")


async def main_async() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8090")
    parser.add_argument("--ws-url", default="ws://127.0.0.1:8090/ws/devices")
    parser.add_argument("--pg-container", default="embedded-ai-coding-postgres-1")
    parser.add_argument("--api-container", default="embedded-ai-coding-control-api-1")
    parser.add_argument("--db", default="control")
    parser.add_argument("--db-user", default="rag")
    args = parser.parse_args()

    psql = lambda sql, tuples=False: psql_run(  # noqa: E731
        args.pg_container, args.db, args.db_user, sql, tuples=tuples)
    org, team, user, device = (str(uuid.uuid4()) for _ in range(4))
    project, conv, binding = (str(uuid.uuid4()) for _ in range(3))
    private = Ed25519PrivateKey.generate()
    public = b64url(private.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw))
    opened = False

    try:
        psql(CLEANUP)
        incarnation = psql("select incarnation_id from control.cluster_meta where id", True)
        env = {**os.environ, "CONTROL_EXPECTED_INCARNATION": incarnation}
        result = await asyncio.to_thread(
            lambda: subprocess.run(["docker", "compose", "up", "-d", "control-api"],
                                   cwd=str(ROOT), env=env, capture_output=True,
                                   text=True, timeout=180))
        if result.returncode:
            print("compose up failed:", (result.stdout + result.stderr)[-400:], file=sys.stderr)
            return 1
        for _ in range(30):
            st = await asyncio.to_thread(
                lambda: subprocess.run(
                    ["docker", "inspect", "-f", "{{.State.Health.Status}}",
                     args.api_container], capture_output=True, text=True).stdout.strip())
            if st == "healthy":
                break
            await asyncio.sleep(2)
        psql("update control.cluster_meta set dispatch_enabled = true where id;")
        opened = True

        phash = await asyncio.to_thread(
            lambda: subprocess.run(
                ["docker", "exec", "-i", args.api_container, "python", "-c",
                 f"from app.security import hash_password; print(hash_password({PASSWORD!r}))"],
                capture_output=True, text=True, timeout=60).stdout.strip())
        psql(f"""
insert into control.organizations (id, slug, name) values ('{org}','{ORG_SLUG}','D6N Verify');
insert into control.teams (id, org_id, slug, name) values ('{team}','{org}','{TEAM_SLUG}','D6N Team');
insert into control.users (id, email, password_hash, display_name)
  values ('{user}','{EMAIL}','{phash}','d6n');
insert into control.team_memberships (team_id, user_id, role) values ('{team}','{user}','admin');
insert into control.projects (id, team_id, owner_id, slug, name)
  values ('{project}','{team}','{user}','d6n-proj','D6N Project');
insert into control.conversations (id, team_id, project_id, owner_id, title)
  values ('{conv}','{team}','{project}','{user}','d6n-conv');
insert into control.devices (id, owner_id, machine_label, public_key)
  values ('{device}','{user}','d6n-device','{public}');
insert into control.device_team_grants (team_id, device_id, granted_by)
  values ('{team}','{device}','{user}');
insert into control.workspace_bindings (
  id, device_id, project_id, workspace_ref, workspace_identity_hash)
  values ('{binding}','{device}','{project}','d6n-ws','hash-d6n');
""")

        import http.cookiejar
        import urllib.request

        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(jar))
        login = urllib.request.Request(
            args.base_url + "/api/v1/auth/login",
            data=json.dumps({"email": EMAIL, "password": PASSWORD}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        with opener.open(login, timeout=10) as response:
            response.read()
        cookie = "; ".join(f"{c.name}={c.value}" for c in jar)

        code, created = await asyncio.to_thread(
            post_json, args.base_url, f"/api/v1/teams/{team}/projects/{project}/tickets",
            {"conversation_id": conv, "idempotency_key": "d6n-t1",
             "request_hash": "r1", "policy_version": "v1",
             "prompt": "D6N artifact negative test"}, cookie)
        if code != 201:
            print("create ticket failed:", code, created, file=sys.stderr)
            return 1
        ticket = created["id"]
        code, dispatched = await asyncio.to_thread(
            post_json, args.base_url, f"/api/v1/teams/{team}/tickets/{ticket}/dispatch",
            {"device_id": device, "workspace_binding_id": binding}, cookie)
        if code != 201:
            print("dispatch failed:", code, dispatched, file=sys.stderr)
            return 1
        assignment_id = dispatched["assignment_id"]
        epoch = int(dispatched["lease_epoch"])
        baseline_files = volume_count(args.api_container)

        content = "x" * 100
        digest = hashlib.sha256(content.encode()).hexdigest()

        async with websockets.connect(args.ws_url) as ws:
            challenge = json.loads(await ws.recv())
            client_nonce = b64url(os.urandom(32))
            payload = (
                bytes(_b64url_decode(challenge["server_nonce"]))
                + bytes(_b64url_decode(client_nonce))
                + uuid.UUID(device).bytes
            )
            await ws.send(json.dumps({
                "type": "hello", "device_id": device,
                "client_nonce": client_nonce,
                "signature": b64url(private.sign(payload)),
            }))
            # hello_ack 之后可能跟着补偿推送的 offer，request_frame 会跳过。
            claim = await request_frame(ws, {
                "type": "claim", "assignment_id": assignment_id, "lease_epoch": epoch,
            }, assignment_id)
            if claim.get("type") != "claim_ack":
                print("claim failed:", claim, file=sys.stderr)
                return 1

            traversal = await request_frame(ws, {
                "type": "artifact.upload", "assignment_id": assignment_id,
                "lease_epoch": epoch, "kind": "../../../escaped.txt",
                "content_class": "sensitive", "content": content,
                "sha256": digest, "size_bytes": len(content),
            }, assignment_id)
            after_traversal = volume_count(args.api_container)

            lying = await request_frame(ws, {
                "type": "artifact.upload", "assignment_id": assignment_id,
                "lease_epoch": epoch, "kind": "diff",
                "content_class": "sensitive", "content": content,
                "sha256": digest, "size_bytes": 1,
            }, assignment_id)
            after_lie = volume_count(args.api_container)

            honest = await request_frame(ws, {
                "type": "artifact.upload", "assignment_id": assignment_id,
                "lease_epoch": epoch, "kind": "diff",
                "content_class": "sensitive", "content": content,
                "sha256": digest, "size_bytes": len(content),
            }, assignment_id)
            rows_after = artifact_rows(args.pg_container, args.db, args.db_user, ticket)
            files_after = volume_count(args.api_container)

        checks = [
            ("traversal kind rejected with 4400",
             traversal.get("type") == "error" and traversal.get("code") == 4400),
            ("traversal error frame carries assignment_id",
             traversal.get("assignment_id") == assignment_id),
            ("traversal wrote nothing to DB or volume",
             after_traversal == baseline_files and traversal.get("type") == "error"),
            ("lying size_bytes rejected with 400",
             lying.get("type") == "error" and lying.get("code") == 400),
            ("size-lie error frame carries assignment_id",
             lying.get("assignment_id") == assignment_id),
            ("size lie wrote nothing to volume", after_lie == baseline_files),
            ("honest upload accepted",
             honest.get("type") == "artifact_ack" and honest.get("ok") is True),
            ("honest upload persisted exactly one artifact", rows_after == 1),
            ("honest upload wrote exactly one file",
             files_after == baseline_files + 1),
        ]
        failed = False
        for label, ok in checks:
            print(f"{'PASS' if ok else 'FAIL'}  {label}")
            failed |= not ok
        if failed:
            print("frames:", traversal, lying, honest, file=sys.stderr)
            return 1
        print("\n=== D6 artifact negatives PASSED ===")
        return 0
    finally:
        if opened:
            psql("update control.cluster_meta set dispatch_enabled = false where id;")
        db_ok = True
        try:
            psql(CLEANUP)
        except RuntimeError as exc:
            db_ok = False
            print("fixture cleanup FAILED:", exc, file=sys.stderr)
        clean = await asyncio.to_thread(
            lambda: subprocess.run(
                ["docker", "exec", args.api_container, "python", "-m",
                 "app.artifact_retention", "--once", "--purge-orphans",
                 "--orphan-age-seconds", "0"],
                capture_output=True, text=True, timeout=120))
        volume_ok = clean.returncode == 0 and volume_count(args.api_container) == 0
        print("fixture cleanup:", "OK" if db_ok else "FAILED")
        print("artifact volume cleanup:", "OK" if volume_ok else "FAILED")
        if not (db_ok and volume_ok):
            raise SystemExit(1)


def _b64url_decode(text: str) -> bytes:
    import base64
    return base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_", validate=True)


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(main_async()))
    finally:
        try:
            from e2e_env import restore_environment

            restore_environment()
        except Exception as exc:  # noqa: BLE001 - 清理失败不能掩盖测试结论
            print(f"environment restore failed: {exc}", file=sys.stderr)
