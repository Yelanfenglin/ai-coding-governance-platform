"""真实 PostgreSQL + WSS 的任务恢复行为测试（提交版，覆盖三条恢复路径）。

1. 执行中断线后离线取消：真实 DeviceClient 重连，确认终态并再次使用同一工作区。
2. 过期未领取的 offer：reconcile 必须回收 OFFERED assignment，释放工作区。
3. 执行后、终态交付前断线：终态必须先落盘，重连补发后服务端不留在 CLAIMED。

固定使用一个一次性团队，结束后按 FK 顺序清理。需要嵌入式 PG + control-api 在运行。
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import http.cookiejar
import json
import secrets
import subprocess
import tempfile
import uuid
from pathlib import Path
from urllib import error, request

import websockets
from app.daemon.config import DaemonConfig
from app.daemon.journal import Journal
from app.daemon.workspace_guard import identity_hash
from app.daemon.ws_client import DeviceClient
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[1]
PASSWORD = "Recovery-verify#2026"


def _psql(args, sql: str) -> subprocess.CompletedProcess:
    cmd = ["docker", "exec", "-i", args.pg_container, "psql", "-U", args.db_user,
           "-d", args.db, "-v", "ON_ERROR_STOP=1", "-At"]
    return subprocess.run(cmd, input=sql, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=120)


def _sql(args, statement: str) -> str:
    result = _psql(args, statement)
    if result.returncode:
        raise RuntimeError((result.stdout + result.stderr)[-1500:])
    return result.stdout.strip()


def _wipe(args, statements: list[str]) -> None:
    for statement in statements:
        _psql(args, statement)  # 逐条执行、忽略错误，避免一处失败阻断清理


async def main_async() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8090")
    parser.add_argument("--ws-url", default="ws://127.0.0.1:8090/ws/devices")
    parser.add_argument("--pg-container", default="embedded-ai-coding-postgres-1")
    parser.add_argument("--api-container", default="embedded-ai-coding-control-api-1")
    parser.add_argument("--db", default="control")
    parser.add_argument("--db-user", default="rag")
    args = parser.parse_args()

    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, ok, detail))
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {detail}" if detail and not ok else ""))

    suffix = uuid.uuid4().hex[:8]
    email = f"recovery-{suffix}@verify.local"
    org, team, user, project, conversation = (str(uuid.uuid4()) for _ in range(5))
    password_hash = subprocess.run(
        ["docker", "exec", args.api_container, "python", "-c",
         f"from app.security import hash_password; print(hash_password({PASSWORD!r}))"],
        capture_output=True, text=True, timeout=60).stdout.strip()

    jar = http.cookiejar.CookieJar()
    opener = request.build_opener(
        request.ProxyHandler({}), request.HTTPCookieProcessor(jar))
    csrf = ""
    base = args.base_url

    def send_http(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        headers = {"Content-Type": "application/json"}
        if csrf:
            headers["X-CSRF-Token"] = csrf
        data = json.dumps(body).encode() if body is not None else None
        req = request.Request(base + path, data=data, headers=headers, method=method)
        try:
            with opener.open(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode() or "{}")
        except error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode() or "{}")

    async def api(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        return await asyncio.to_thread(send_http, method, path, body)

    def b64(value: bytes) -> str:
        return base64.urlsafe_b64encode(value).decode().rstrip("=")

    async def new_device(workspace: Path | None = None) -> tuple[str, str, Ed25519PrivateKey]:
        device, binding = str(uuid.uuid4()), str(uuid.uuid4())
        key = Ed25519PrivateKey.generate()
        public = b64(key.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw))
        identity = (identity_hash(workspace.resolve(), device) if workspace
                    else "recovery-" + uuid.uuid4().hex)
        _sql(args, (
            f"insert into control.devices(id,owner_id,machine_label,public_key) "
            f"  values('{device}','{user}','recovery-device','{public}');"
            f"insert into control.device_team_grants(team_id,device_id,granted_by) "
            f"  values('{team}','{device}','{user}');"
            f"insert into control.workspace_bindings(id,device_id,project_id,workspace_ref,workspace_identity_hash) "
            f"  values('{binding}','{device}','{project}','recovery-ws','{identity}');"
        ))
        return device, binding, key

    async def handshake(ws, device: str, key: Ed25519PrivateKey) -> None:
        challenge = json.loads(await asyncio.wait_for(ws.recv(), 5))
        nonce = base64.urlsafe_b64decode(
            challenge["server_nonce"] + "=" * (-len(challenge["server_nonce"]) % 4))
        client_nonce = secrets.token_bytes(32)
        await ws.send(json.dumps({
            "type": "hello", "device_id": device, "client_nonce": b64(client_nonce),
            "signature": b64(key.sign(nonce + client_nonce + uuid.UUID(device).bytes)),
            "protocol_version": 2,
        }))
        ack = json.loads(await asyncio.wait_for(ws.recv(), 5))
        assert ack["type"] == "hello_ack", ack

    async def frame(ws, payload: dict) -> dict:
        request_id = uuid.uuid4().hex
        await ws.send(json.dumps({**payload, "request_id": request_id}))
        while True:
            reply = json.loads(await asyncio.wait_for(ws.recv(), 5))
            if reply.get("request_id") == request_id:
                return reply

    async def make_ticket(label: str) -> str:
        code, data = await api(
            "POST", f"/api/v1/teams/{team}/projects/{project}/tickets",
            {"conversation_id": conversation, "idempotency_key": "rec-" + uuid.uuid4().hex,
             "request_hash": uuid.uuid4().hex, "policy_version": "recovery", "prompt": label})
        assert code == 201, (code, data)
        return data["id"]

    async def dispatch(ticket_id: str, device: str, binding: str) -> tuple[int, dict]:
        return await api(
            "POST", f"/api/v1/teams/{team}/tickets/{ticket_id}/dispatch",
            {"device_id": device, "workspace_binding_id": binding})

    async def wait_status(ticket_id: str, expected: str) -> None:
        for _ in range(80):
            code, detail = await api("GET", f"/api/v1/teams/{team}/tickets/{ticket_id}")
            if code == 200 and detail["status"] == expected:
                return
            await asyncio.sleep(0.1)
        raise AssertionError(f"ticket did not reach {expected}: {detail}")

    try:
        _sql(args, (
            f"insert into control.organizations(id,slug,name) values('{org}','{uuid.uuid4().hex}','Recovery');"
            f"insert into control.teams(id,org_id,slug,name) "
            f"  values('{team}','{org}','rec-team-{suffix}','Recovery');"
            f"insert into control.users(id,email,password_hash,display_name) "
            f"  values('{user}','{email}','{password_hash}','recovery');"
            f"insert into control.team_memberships(team_id,user_id,role) values('{team}','{user}','admin');"
            f"insert into control.projects(id,team_id,owner_id,slug,name) "
            f"  values('{project}','{team}','{user}','recovery-project','Recovery');"
            f"insert into control.conversations(id,team_id,project_id,owner_id,title) "
            f"  values('{conversation}','{team}','{project}','{user}','Recovery');"
        ))
        code, login = await api("POST", "/api/v1/auth/login",
                                {"email": email, "password": PASSWORD})
        assert code == 200, (code, login)
        csrf = login["csrf_token"]
        # 派工需要闸门打开；结束恢复为静止态（false）。
        _sql(args, "update control.cluster_meta set dispatch_enabled=true where id;")

        # 1) 真正停止执行、确认取消并释放工作区，不能只证明消息送达。
        folder = Path(tempfile.mkdtemp(prefix="recovery-cancel-"))
        workspace = folder / "workspace"
        workspace.mkdir()
        device, binding, key = await new_device(workspace)
        journal = Journal(folder / "journal")
        started, stopped = asyncio.Event(), asyncio.Event()
        runs = 0
        connections = {}

        async def cancellable_runner(_args, *, event_sink=None, **_kwargs):
            nonlocal runs
            runs += 1
            event_sink({"step": "started", "run": runs})
            if runs == 1:
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    stopped.set()
            return 0

        @contextlib.asynccontextmanager
        async def connect(url):
            async with websockets.connect(url) as socket:
                connections["ws"] = socket
                yield socket

        config = DaemonConfig(
            ws_url=args.ws_url, device_id=device,
            private_key=key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                                         serialization.NoEncryption()),
            journal_dir=journal.root, workspace=workspace)
        client = DeviceClient(config, journal, runner=cancellable_runner,
                              args_factory=lambda _o: argparse.Namespace(), connect=connect)
        session = asyncio.create_task(client.run_session())
        ticket = await make_ticket("offline cancel")
        try:
            code, offer = await dispatch(ticket, device, binding)
            assert code == 201, (code, offer)
            await asyncio.wait_for(started.wait(), 10)
            await connections["ws"].close(code=1012, reason="recovery: transport interruption")
            await asyncio.wait_for(session, 10)
        finally:
            session.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await session
        check("disconnect stops local execution and persists terminal intent",
              stopped.is_set() and journal.load(offer["assignment_id"])["state"] == "failed"
              and len(journal.pending_controls()) == 1)
        code, cancelled = await api("POST", f"/api/v1/teams/{team}/tickets/{ticket}/cancel", {})
        assert code == 200, (code, cancelled)
        # A five-minute offline period must not make a still-required stop confirmation disappear.
        _sql(args, "update control.dispatch_commands set expires_at=now()-interval '10 minutes' "
                   f"where assignment_id='{offer['assignment_id']}' and kind='cancel';")
        session = asyncio.create_task(client.run_session())
        try:
            await wait_status(ticket, "CANCELLED")
            for _ in range(40):
                if journal.load(offer["assignment_id"])["state"] == "cancelled":
                    break
                await asyncio.sleep(0.05)
            check("expired offline cancel acknowledged and terminal state closed",
                  journal.load(offer["assignment_id"])["state"] == "cancelled"
                  and journal.pending_controls() == [])
            next_ticket = await make_ticket("reuse workspace after cancellation")
            code, next_offer = await dispatch(next_ticket, device, binding)
            assert code == 201, (code, next_offer)
            await wait_status(next_ticket, "COMPLETED")
            check("cancelled workspace accepts and completes a new task", runs == 2)
        finally:
            session.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await session

        # 2) 过期未领取的 offer 必须被 reconcile 回收
        device, binding, key = await new_device()
        ticket = await make_ticket("expired offer")
        code, offer = await dispatch(ticket, device, binding)
        assert code == 201, (code, offer)
        _sql(args, "update control.dispatch_commands set expires_at = now() - interval '1 second' "
                   f"where assignment_id = '{offer['assignment_id']}' and kind = 'offer';")
        reconcile = subprocess.run(
            ["docker", "exec", args.api_container, "python", "-c",
             "import json; from app.reconcile import _run, run_once; print(json.dumps(_run(run_once())))"],
            capture_output=True, text=True, timeout=60)
        state = _sql(args, "select a.state||'|'||t.status from control.assignments a "
                           f"join control.tickets t on t.id = a.ticket_id where a.id = '{offer['assignment_id']}'")
        check("expired offer reconciled and workspace freed",
              state == "CANCELLED|CANCELLED",
              f"state={state} reconcile={reconcile.stdout.strip()}")

        # 3) 执行后、终态交付前断线：终态先落盘，重连补发
        folder = Path(tempfile.mkdtemp(prefix="recovery-"))
        workspace = folder / "workspace"
        workspace.mkdir()
        device, binding, key = await new_device(workspace)
        journal = Journal(folder / "journal")

        async def runner(_args, *, event_sink=None, **_kwargs):
            event_sink({"step": "executed before disconnect"})
            (workspace / "result.py").write_text("print('done')\n", encoding="utf-8")
            return 0

        config = DaemonConfig(
            ws_url=args.ws_url, device_id=device,
            private_key=key.private_bytes(
                serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                serialization.NoEncryption()),
            journal_dir=journal.root, workspace=workspace)
        client = DeviceClient(config, journal, runner=runner,
                              args_factory=lambda o: argparse.Namespace(question=o.get("prompt", "")))
        original_upload = client._upload_diff

        async def close_before_upload(ws, *a, **k):
            await ws.close(code=1012, reason="recovery: disconnect after execution")
            return await original_upload(ws, *a, **k)

        client._upload_diff = close_before_upload  # type: ignore[method-assign]
        finished = asyncio.Event()
        original_handle = client._handle_offer

        async def observe(ws, offer):
            try:
                await original_handle(ws, offer)
            except Exception:  # noqa: BLE001 - 断线是预期行为
                pass
            finally:
                finished.set()

        client._handle_offer = observe  # type: ignore[method-assign]
        ticket = await make_ticket("disconnect before final")
        async with websockets.connect(args.ws_url) as ws:
            await client._handshake(ws)
            receiver = asyncio.create_task(client._receive_loop(ws))
            try:
                code, offer = await dispatch(ticket, device, binding)
                assert code == 201, (code, offer)
                await asyncio.wait_for(finished.wait(), 10)
            finally:
                receiver.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await receiver
        controls_before = len(journal.pending_controls())
        client._upload_diff = original_upload  # type: ignore[method-assign]
        async with websockets.connect(args.ws_url) as ws:
            await client._handshake(ws)
            receiver = asyncio.create_task(client._receive_loop(ws))
            try:
                await client._flush_outbox(ws)
            finally:
                receiver.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await receiver
        state = _sql(args, "select a.state||'|'||t.status from control.assignments a "
                           f"join control.tickets t on t.id = a.ticket_id where a.id = '{offer['assignment_id']}'")
        events = int(_sql(args, "select count(*) from control.ticket_events "
                                f"where ticket_id = '{ticket}' and type = 'daemon.event'"))
        check("terminal persisted before delivery and replayed",
              controls_before >= 1 and state == "FAILED|FAILED" and events >= 1,
              f"controls_before={controls_before} state={state} events={events}")

    finally:
        _sql(args, "update control.cluster_meta set dispatch_enabled=false where id;")
        _wipe(args, [
            f"delete from control.ticket_events where team_id = '{team}'",
            f"delete from control.approvals where team_id = '{team}'",
            f"delete from control.artifacts where team_id = '{team}'",
            "delete from control.assignment_leases where assignment_id in "
            f"(select id from control.assignments where team_id = '{team}')",
            f"delete from control.dispatch_commands where team_id = '{team}'",
            f"delete from control.assignments where team_id = '{team}'",
            f"delete from control.tickets where team_id = '{team}'",
            f"delete from control.conversations where team_id = '{team}'",
            "delete from control.workspace_bindings where device_id in "
            f"(select id from control.devices where owner_id = '{user}')",
            f"delete from control.device_team_grants where team_id = '{team}'",
            f"delete from control.devices where owner_id = '{user}'",
            f"delete from control.projects where team_id = '{team}'",
            f"delete from control.team_memberships where team_id = '{team}'",
            f"delete from control.audit_events where team_id = '{team}'",
            f"delete from control.outbox_events where team_id = '{team}'",
            f"delete from control.domain_events where team_id = '{team}'",
            f"delete from control.automation_rules where team_id = '{team}'",
            f"delete from control.pairing_codes where team_id = '{team}'",
            f"delete from control.git_integrations where team_id = '{team}'",
            f"delete from control.teams where id = '{team}'",
            f"delete from control.organizations where id = '{org}'",
            f"delete from control.users where id = '{user}'",
        ])

    passed = sum(1 for _, ok, _ in checks if ok)
    print(f"\nRecovery: {passed}/{len(checks)} checks passed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main_async()))
