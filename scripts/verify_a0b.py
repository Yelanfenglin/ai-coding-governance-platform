"""A0b 真实容器验收：N-1 协议兼容 + goaway/drain 滚动发布。

- 用真实 WSS + PoP 签名模拟 v1/v2/过老/过新客户端；
- 用真实 DeviceClient 在线，触发 admin drain，验证广播、ready 摘流量、
  派工 409、新连接被 goaway 拒绝，以及 daemon 侧 drain 状态；
- release 后验证恢复。全程只用镜像，清理 fixture 与 DB 状态。

运行：
    PYTHONPATH=apps/agent-runtime apps/agent-runtime/.venv/Scripts/python.exe \
        scripts/verify_a0b.py
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import http.cookiejar
import json
import secrets
import subprocess
import sys
import tempfile
import urllib.request
import uuid
from pathlib import Path

import websockets
from app.daemon.config import DaemonConfig
from app.daemon.journal import Journal
from app.daemon.protocol import PROTOCOL_VERSION
from app.daemon.ws_client import DeviceClient
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from verify_d6_e2e import CLEANUP as _E2E_CLEANUP
from verify_d6_e2e import post_json

PASSWORD = "A0B#2026"
ORG_SLUG = "a0a-a0b-verify"
TEAM_SLUG = "a0b-a"
EMAIL = "a0a-a0b-admin@example.com"
ROOT = Path(__file__).resolve().parents[1]
CLEANUP = _E2E_CLEANUP.replace("d6e", "a0b")
API = "embedded-ai-coding-control-api-1"
PG = "embedded-ai-coding-postgres-1"


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def b64url_decode(text: str) -> bytes:
    return base64.b64decode(text + "=" * (-len(text) % 4),
                            altchars=b"-_", validate=True)


def psql(sql: str, *, tuples: bool = False) -> str:
    cmd = ["docker", "exec", "-i", PG, "psql", "-U", "rag", "-d", "control",
           "-v", "ON_ERROR_STOP=1"]
    if tuples:
        cmd.append("-At")
    result = subprocess.run(cmd, input=sql, capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=120)
    if result.returncode:
        raise RuntimeError(f"psql failed: {(result.stdout + result.stderr)[-500:]}")
    return result.stdout.strip()


def get_json(base: str, path: str) -> tuple[int, dict]:
    import urllib.error

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(urllib.request.Request(base + path), timeout=10) as response:
            return response.status, json.loads(response.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode() or "{}")


def post_admin(base: str, path: str, body: dict, cookie: str, csrf: str,
               method: str = "POST") -> tuple[int, dict]:
    import urllib.error

    data = json.dumps(body).encode() if body else None
    request = urllib.request.Request(
        base + path, data=data,
        headers={"Content-Type": "application/json", "Cookie": cookie,
                 "X-CSRF-Token": csrf}, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=10) as response:
            return response.status, json.loads(response.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode() or "{}")


def hello_frame(private: Ed25519PrivateKey, device_id: str, server_nonce: str,
                version: int | None) -> dict:
    client_nonce = b64url(secrets.token_bytes(32))
    payload = (b64url_decode(server_nonce) + b64url_decode(client_nonce)
               + uuid.UUID(device_id).bytes)
    frame = {
        "type": "hello", "device_id": device_id,
        "client_nonce": client_nonce,
        "signature": b64url(private.sign(payload)),
    }
    if version is not None:
        frame["protocol_version"] = version
    return frame


async def probe_handshake(ws_url: str, private: Ed25519PrivateKey,
                          device_id: str, version: int | None) -> tuple[dict | None, int | None]:
    """返回 (第一帧, close code)。服务端拒绝时第一帧为 None。"""
    async with websockets.connect(ws_url) as ws:
        challenge = json.loads(await ws.recv())
        await ws.send(json.dumps(hello_frame(private, device_id,
                                             challenge["server_nonce"], version)))
        try:
            frame = json.loads(await asyncio.wait_for(ws.recv(), timeout=8))
            return frame, None
        except websockets.exceptions.ConnectionClosed as exc:
            return None, exc.code


async def main_async() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8090")
    parser.add_argument("--ws-url", default="ws://127.0.0.1:8090/ws/devices")
    args = parser.parse_args()

    org, team, user, device = (str(uuid.uuid4()) for _ in range(4))
    random_ticket = str(uuid.uuid4())
    private = Ed25519PrivateKey.generate()
    public = b64url(private.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw))
    journal_dir = Path(tempfile.mkdtemp(prefix="a0b-journal-"))
    workspace = journal_dir / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    daemon_task: asyncio.Task | None = None

    try:
        psql(CLEANUP)
        phash = subprocess.run(
            ["docker", "exec", "-i", API, "python", "-c",
             f"from app.security import hash_password; print(hash_password({PASSWORD!r}))"],
            capture_output=True, text=True, timeout=60).stdout.strip()
        psql(f"""
insert into control.organizations (id, slug, name) values ('{org}','{ORG_SLUG}','A0B Verify');
insert into control.teams (id, org_id, slug, name) values ('{team}','{org}','{TEAM_SLUG}','A0B Team');
insert into control.users (id, email, password_hash, display_name)
  values ('{user}','{EMAIL}','{phash}','a0b');
insert into control.team_memberships (team_id, user_id, role) values ('{team}','{user}','admin');
insert into control.devices (id, owner_id, machine_label, public_key)
  values ('{device}','{user}','a0b-device','{public}');
insert into control.device_team_grants (team_id, device_id, granted_by)
  values ('{team}','{device}','{user}');
update control.users set is_platform_admin = true where id = '{user}';
""")

        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(jar))
        login = urllib.request.Request(
            args.base_url + "/api/v1/auth/login",
            data=json.dumps({"email": EMAIL, "password": PASSWORD}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        with opener.open(login, timeout=10) as response:
            csrf = json.loads(response.read().decode())["csrf_token"]
        cookie = "; ".join(f"{c.name}={c.value}" for c in jar)

        # --- A0b-1：N-1 协议兼容 ---
        n1_frame, n1_close = await probe_handshake(args.ws_url, private, device, None)
        v2_frame, v2_close = await probe_handshake(
            args.ws_url, private, device, PROTOCOL_VERSION)
        old_frame, old_close = await probe_handshake(args.ws_url, private, device, 0)
        new_frame, new_close = await probe_handshake(
            args.ws_url, private, device, PROTOCOL_VERSION + 1)

        # --- A0b-2：goaway / drain（真实 DeviceClient 在线）---
        config = DaemonConfig(
            ws_url=args.ws_url, device_id=device,
            private_key=private.private_bytes(
                serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                serialization.NoEncryption()),
            journal_dir=journal_dir / "journal", workspace=workspace,
        )
        client = DeviceClient(
            config, Journal(config.journal_dir),
            runner=lambda *a, **k: None,
            args_factory=lambda offer: argparse.Namespace(
                question=offer.get("prompt", "")),
        )
        daemon_task = asyncio.create_task(client.run_session())
        await asyncio.sleep(1.5)

        drain_code, drain_body = await asyncio.to_thread(
            post_admin, args.base_url, "/api/v1/admin/drain",
            {"reason": "a0b_verify", "reconnect_after_ms": 1500,
             "drain_timeout_seconds": 5}, cookie, csrf)
        await asyncio.sleep(1.0)
        draining_ready = await asyncio.to_thread(
            get_json, args.base_url, "/health/ready")
        draining_dispatch = await asyncio.to_thread(
            post_json, args.base_url,
            f"/api/v1/teams/{team}/tickets/{random_ticket}/dispatch",
            {"device_id": str(uuid.uuid4()),
             "workspace_binding_id": str(uuid.uuid4())}, cookie)
        new_conn_frame, new_conn_close = await probe_handshake(
            args.ws_url, private, device, PROTOCOL_VERSION)

        release_code, release_body = await asyncio.to_thread(
            post_admin, args.base_url, "/api/v1/admin/drain", {}, cookie, csrf, "DELETE")
        restored_ready = await asyncio.to_thread(
            get_json, args.base_url, "/health/ready")

        checks = [
            ("N-1 client (no version field) still gets hello_ack",
             n1_frame is not None and n1_frame.get("type") == "hello_ack"
             and n1_frame.get("negotiated_protocol_version") == 1),
            ("N-1 rejection does not close the socket", n1_close is None),
            ("v2 hello_ack advertises version and goaway capability",
             v2_frame is not None and v2_frame.get("protocol_version") == PROTOCOL_VERSION
             and "goaway" in v2_frame.get("capabilities", [])),
            ("too-old client closed 4409", old_frame is None and old_close == 4409),
            ("too-new client closed 4409", new_frame is None and new_close == 4409),
            ("drain endpoint accepted and notified online device",
             drain_code == 200 and drain_body.get("draining") is True
             and drain_body.get("notified", 0) >= 1),
            ("real daemon received goaway and started draining",
             client._goaway.is_set() and client._draining is True),
            ("daemon honours reconnect_after_ms", client._reconnect_delay == 1.5),
            ("ready=false with reason draining during drain",
             draining_ready[1].get("ready") is False
             and draining_ready[1].get("reason") == "draining"),
            ("dispatch rejected 409 with reason draining",
             draining_dispatch[0] == 409
             and draining_dispatch[1].get("detail", {}).get("reason") == "draining"),
            ("new connection gets goaway instead of hello_ack",
             new_conn_frame is not None
             and new_conn_frame.get("type") == "goaway"),
            ("release restores ready",
             release_code == 200 and release_body.get("draining") is False
             and restored_ready[1].get("ready") is True),
        ]
        failed = False
        for label, ok in checks:
            print(f"{'PASS' if ok else 'FAIL'}  {label}")
            failed |= not ok
        if failed:
            print("diagnostics:", n1_frame, v2_frame, old_close, new_close,
                  drain_body, draining_dispatch, new_conn_frame,
                  restored_ready, file=sys.stderr)
            return 1
        print("\n=== A0b protocol + drain PASSED ===")
        return 0
    finally:
        if daemon_task is not None:
            daemon_task.cancel()
            try:
                await daemon_task
            except (asyncio.CancelledError, Exception):
                pass
        psql(f"update control.users set is_platform_admin = false where email = '{EMAIL}';")
        psql("update control.cluster_meta set draining = false, "
             "dispatch_enabled = false where id;")
        try:
            psql(CLEANUP)
            print("fixture cleanup: OK")
        except RuntimeError as exc:
            print("fixture cleanup: FAILED", exc, file=sys.stderr)
            raise SystemExit(1) from exc


if __name__ == "__main__":
    if sys.platform == "win32":
        loop = asyncio.SelectorEventLoop()
        try:
            code = loop.run_until_complete(main_async())
        finally:
            loop.close()
        raise SystemExit(code)
    raise SystemExit(asyncio.run(main_async()))
