"""D6-2 端到端：pair → dispatch → offer → claim → execute → event → ack → final。

daemon 用注入式 fake runner（不碰真实模型），只验证协议链路与落库语义：
assignment FINISHED、ticket COMPLETED、daemon 事件按 source_sequence 落库、
outbox 在 ack 后清空。临时开闸，finally 恢复。

运行（需要 agent-runtime 的 venv，含 websockets/cryptography）：
    PYTHONPATH=apps/agent-runtime apps/agent-runtime/.venv/Scripts/python.exe \
        scripts/verify_d6_e2e.py
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

from app.daemon.config import DaemonConfig
from app.daemon.journal import Journal
from app.daemon.workspace_guard import identity_hash
from app.daemon.ws_client import DeviceClient
from control_e2e import apply_csrf
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

PASSWORD = "D6E2E#2026"
ORG_SLUG = "a0a-d6e-verify"
TEAM_SLUG = "d6e-a"
EMAIL = "a0a-d6e-admin@example.com"
ROOT = Path(__file__).resolve().parents[1]

CLEANUP = """
delete from control.audit_events where team_id in
  (select id from control.teams where slug like 'd6e-%');
delete from control.ticket_events where ticket_id in
  (select id from control.tickets where idempotency_key like 'd6e-%');
delete from control.event_stream_cursors where stream_id in
  (select id from control.tickets where idempotency_key like 'd6e-%');
delete from control.assignment_leases where assignment_id in
  (select id from control.assignments where ticket_id in
    (select id from control.tickets where idempotency_key like 'd6e-%'));
delete from control.dispatch_commands where assignment_id in
  (select id from control.assignments where ticket_id in
    (select id from control.tickets where idempotency_key like 'd6e-%'));
delete from control.assignments where ticket_id in
  (select id from control.tickets where idempotency_key like 'd6e-%');
delete from control.domain_events where aggregate_id in
  (select id from control.tickets where idempotency_key like 'd6e-%');
delete from control.artifacts where ticket_id in
  (select id from control.tickets where idempotency_key like 'd6e-%');
delete from control.tickets where idempotency_key like 'd6e-%';
delete from control.workspace_bindings where workspace_ref like 'd6e-%';
delete from control.conversations where title like 'd6e-%';
delete from control.projects where slug like 'd6e-%';
delete from control.device_credentials where device_id in
  (select id from control.devices where machine_label like 'd6e-%');
delete from control.device_team_grants where device_id in
  (select id from control.devices where machine_label like 'd6e-%');
delete from control.devices where machine_label like 'd6e-%';
delete from control.auth_sessions where user_id in
  (select id from control.users where email like 'a0a-d6e-%@example.com');
delete from control.team_memberships where user_id in
  (select id from control.users where email like 'a0a-d6e-%@example.com');
delete from control.team_memberships where team_id in
  (select id from control.teams where slug like 'd6e-%');
delete from control.users where email like 'a0a-d6e-%@example.com';
delete from control.teams where slug like 'd6e-%';
delete from control.organizations where slug = 'a0a-d6e-verify';
"""


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def cleanup_artifact_volume(api_container: str) -> tuple[bool, str]:
    """DB 清理之后，用**容器内**的 retention 任务删孤儿文件并核对卷已空。

    不手工 `rm` 通配、不依赖宿主路径；同时验证镜像里确实含该模块（缺模块会直接失败）。
    """
    run = subprocess.run(
        ["docker", "exec", api_container, "python", "-m", "app.artifact_retention",
         "--once", "--purge-orphans", "--orphan-age-seconds", "0"],
        capture_output=True, text=True, timeout=120, encoding="utf-8", errors="replace")
    check = subprocess.run(
        ["docker", "exec", api_container, "sh", "-c",
         "ls -1 /data/artifacts/*.diff 2>/dev/null | wc -l"],
        capture_output=True, text=True, timeout=60, encoding="utf-8", errors="replace")
    remaining = check.stdout.strip()
    ok = run.returncode == 0 and remaining == "0"
    detail = (run.stdout + run.stderr).strip()[-200:] + f" | remaining={remaining}"
    return ok, detail


def get_json(base: str, path: str, cookie: str) -> tuple[int, dict]:
    import urllib.error
    import urllib.request

    req = urllib.request.Request(base + path, headers={"Cookie": cookie}, method="GET")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=10) as response:
            return response.status, json.loads(response.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode() or "{}")


def get_raw(base: str, path: str, cookie: str) -> tuple[int, str]:
    import urllib.error
    import urllib.request

    req = urllib.request.Request(base + path, headers={"Cookie": cookie}, method="GET")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=10) as response:
            return response.status, response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")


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


async def main_async() -> int:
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
    private = Ed25519PrivateKey.generate()
    public = b64url(private.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw))
    opened = False
    daemon_task: asyncio.Task | None = None
    journal_dir = Path(tempfile.mkdtemp(prefix="d6e-journal-"))
    workspace = journal_dir / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    journal_root = journal_dir / "journal"
    # A0b：绑定真实 canonical 工作区身份，daemon 会用它核对本地 realpath。
    workspace_identity = identity_hash(workspace.resolve(), device)

    try:
        await asyncio.to_thread(psql, CLEANUP)
        incarnation = (await asyncio.to_thread(
            psql, "select incarnation_id from control.cluster_meta where id", tuples_only=True
        )).stdout.strip()
        env = {**os.environ, "CONTROL_EXPECTED_INCARNATION": incarnation}
        r = await asyncio.to_thread(
            lambda: subprocess.run(["docker", "compose", "up", "-d", "control-api"],
                                   cwd=str(ROOT), env=env, capture_output=True, text=True,
                                   timeout=180))
        if r.returncode:
            print("compose up failed:", (r.stdout + r.stderr)[-400:], file=sys.stderr)
            return 1
        for _ in range(30):
            st = (await asyncio.to_thread(
                lambda: subprocess.run(
                    ["docker", "inspect", "-f", "{{.State.Health.Status}}",
                     "embedded-ai-coding-control-api-1"],
                    capture_output=True, text=True).stdout.strip()))
            if st == "healthy":
                break
            await asyncio.sleep(2)
        await asyncio.to_thread(psql, "update control.cluster_meta set dispatch_enabled = true where id;")
        opened = True

        h = await asyncio.to_thread(
            lambda: subprocess.run(
                ["docker", "exec", "-i", args.api_container, "python", "-c",
                 f"from app.security import hash_password; print(hash_password({PASSWORD!r}))"],
                capture_output=True, text=True, timeout=60))
        phash = h.stdout.strip()
        fixture = f"""
insert into control.organizations (id, slug, name) values ('{org}','{ORG_SLUG}','D6E Verify');
insert into control.teams (id, org_id, slug, name) values ('{team}','{org}','{TEAM_SLUG}','D6E Team');
insert into control.users (id, email, password_hash, display_name)
  values ('{user}','{EMAIL}','{phash}','d6e');
insert into control.team_memberships (team_id, user_id, role) values ('{team}','{user}','admin');
insert into control.projects (id, team_id, owner_id, slug, name)
  values ('{project}','{team}','{user}','d6e-proj','D6E Project');
insert into control.conversations (id, team_id, project_id, owner_id, title)
  values ('{conv}','{team}','{project}','{user}','d6e-conv');
insert into control.devices (id, owner_id, machine_label, public_key)
  values ('{device}','{user}','d6e-device','{public}');
insert into control.device_team_grants (team_id, device_id, granted_by)
  values ('{team}','{device}','{user}');
insert into control.workspace_bindings (
  id, device_id, project_id, workspace_ref, workspace_identity_hash)
  values ('{binding}','{device}','{project}','d6e-ws','{workspace_identity}');
"""
        r = await asyncio.to_thread(psql, fixture)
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

        # 通过 API 真实建票（inline 加密），而不是直接插占位密文。
        prompt_text = "D6E: produce a patch for the sample project"
        code, created = await asyncio.to_thread(
            post_json, args.base_url, f"/api/v1/teams/{team}/projects/{project}/tickets",
            {"conversation_id": conv, "idempotency_key": "d6e-t1",
             "request_hash": "r1", "policy_version": "v1", "prompt": prompt_text},
            cookie)
        if code != 201:
            print("create ticket failed:", code, created, file=sys.stderr)
            return 1
        ticket = created["id"]

        config = DaemonConfig(
            ws_url=args.ws_url, device_id=device,
            private_key=private.private_bytes(
                serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                serialization.NoEncryption()),
            journal_dir=journal_root, workspace=workspace,
        )
        journal = Journal(journal_root)
        executed: list[str] = []
        seen_prompt: list[str] = []

        async def fake_runner(runner_args, *, cancel_event=None, event_sink=None, **_kwargs):
            question = str(runner_args.question)
            executed.append(question)
            if "cancel me" in question:
                event_sink({"step": "started"})
                for _ in range(200):
                    if cancel_event is not None and cancel_event.is_set():
                        return 130
                    await asyncio.sleep(0.05)
                return 1
            seen_prompt.append(question)
            (workspace / "app.py").write_text(
                "print('hello from daemon')\n", encoding="utf-8"
            )
            event_sink({"step": "plan"})
            event_sink({"step": "apply"})
            return 0

        seen_identity: list[str] = []

        def args_factory(offer: dict) -> argparse.Namespace:
            # A0b：验证服务端确实把 canonical 工作区身份随 offer 下发了。
            seen_identity.append(str(offer.get("workspace_identity_hash") or ""))
            return argparse.Namespace(question=offer.get("prompt", ""))

        client = DeviceClient(config, journal, runner=fake_runner,
                              args_factory=args_factory)
        daemon_task = asyncio.create_task(client.run_session())
        await asyncio.sleep(2)  # 等 hello 完成，确保走在线推送而不是重连补偿

        code, dispatched = await asyncio.to_thread(
            post_json, args.base_url, f"/api/v1/teams/{team}/tickets/{ticket}/dispatch",
            {"device_id": device, "workspace_binding_id": binding}, cookie)
        if code != 201:
            print("dispatch failed:", code, dispatched, file=sys.stderr)
            return 1
        assignment_id = dispatched["assignment_id"]

        state = ""
        for _ in range(60):
            row = await asyncio.to_thread(
                psql, f"select t.status, a.state from control.tickets t "
                      f"join control.assignments a on a.ticket_id = t.id "
                      f"where t.id = '{ticket}'", tuples_only=True)
            state = row.stdout.strip()
            if state == "COMPLETED|FINISHED":
                break
            await asyncio.sleep(1)

        events = await asyncio.to_thread(
            psql, "select ticket_sequence, source_sequence, type from control.ticket_events "
                  f"where ticket_id = '{ticket}' order by ticket_sequence", tuples_only=True)
        event_rows = [line.split("|") for line in events.stdout.strip().splitlines() if line]
        daemon_events = [r for r in event_rows if r[1] not in ("", None)]
        outbox_left = journal.pending_events(assignment_id)

        # 在线 cancel：daemon 执行中收到 cancel.request → cancel_event → cancel_ack
        cancel_prompt = "D6E: cancel me"
        code, created2 = await asyncio.to_thread(
            post_json, args.base_url, f"/api/v1/teams/{team}/projects/{project}/tickets",
            {"conversation_id": conv, "idempotency_key": "d6e-t2",
             "request_hash": "r2", "policy_version": "v1", "prompt": cancel_prompt},
            cookie)
        ticket2 = created2["id"]
        code, dispatched2 = await asyncio.to_thread(
            post_json, args.base_url, f"/api/v1/teams/{team}/tickets/{ticket2}/dispatch",
            {"device_id": device, "workspace_binding_id": binding}, cookie)

        state2 = ""
        for _ in range(40):
            row = await asyncio.to_thread(
                psql, "select state from control.assignments "
                      f"where ticket_id = '{ticket2}'", tuples_only=True)
            if row.stdout.strip() == "CLAIMED":
                break
            await asyncio.sleep(0.5)

        code, cancelled = await asyncio.to_thread(
            post_json, args.base_url, f"/api/v1/teams/{team}/tickets/{ticket2}/cancel",
            {"reason": "e2e"}, cookie)
        for _ in range(60):
            row = await asyncio.to_thread(
                psql, "select t.status, a.state from control.tickets t "
                      "join control.assignments a on a.ticket_id = t.id "
                      f"where t.id = '{ticket2}'", tuples_only=True)
            state2 = row.stdout.strip()
            if state2 == "CANCELLED|CANCELLED":
                break
            await asyncio.sleep(0.5)
        # 服务端 CANCELLED 时 daemon 才刚收到 cancel_ack，落 journal 有毫秒级延迟。
        journal2: dict = {}
        for _ in range(25):
            journal2 = journal.load(dispatched2["assignment_id"]) or {}
            if journal2.get("state") == "cancelled":
                break
            await asyncio.sleep(0.2)

        # final_ack 若缺 assignment_id，daemon 的 future 会超时、journal 终态落不下去，
        # 但服务端 ticket 早已 COMPLETED——只有验 journal 才能抓到这个回归。
        journal1: dict = {}
        for _ in range(25):
            journal1 = journal.load(assignment_id) or {}
            if journal1.get("state") == "finished":
                break
            await asyncio.sleep(0.2)

        # 事件/审计落库有毫秒级竞态，硬编码 timeline 总数会偶发失败。
        # 改为按 source 统计并重试查询，只断言「该有的都在」而不是精确条数。
        audit_code, audit, timeline_rows, ticket_rows = 0, {}, [], []
        for _ in range(20):
            audit_code, audit = await asyncio.to_thread(
                get_json, args.base_url,
                f"/api/v1/teams/{team}/tickets/{ticket}/audit", cookie)
            timeline_rows = audit.get("timeline", [])
            ticket_rows = [r for r in timeline_rows if r.get("source") == "ticket_event"]
            if audit_code == 200 and len(ticket_rows) >= 4 and any(
                r.get("type") == "ticket.created" for r in ticket_rows
            ):
                break
            await asyncio.sleep(0.25)

        # Diff 工件：上传 → 列表 → 下载 → 跨团队 404 → 审计
        code, arts = await asyncio.to_thread(
            get_json, args.base_url,
            f"/api/v1/teams/{team}/artifacts?ticket_id={ticket}", cookie)
        diff_artifacts = [a for a in arts.get("artifacts", []) if a.get("kind") == "diff"]
        artifact_id = diff_artifacts[0]["id"] if diff_artifacts else ""
        code, body = await asyncio.to_thread(
            get_raw, args.base_url,
            f"/api/v1/teams/{team}/artifacts/{artifact_id}", cookie)
        cross_code, _ = await asyncio.to_thread(
            get_json, args.base_url,
            f"/api/v1/teams/{uuid.uuid4()}/artifacts/{artifact_id}", cookie)
        audit_count = (await asyncio.to_thread(
            psql, "select count(*) from control.audit_events "
                  f"where action = 'artifact.downloaded' and resource_id = '{artifact_id}'",
            tuples_only=True)).stdout.strip()

        checks = [
            ("diff artifact uploaded and available",
             bool(artifact_id) and diff_artifacts[0].get("available") is True),
            ("diff downloads with expected content",
             code == 200 and "print('hello from daemon')" in body),
            ("cross-team artifact download 404", cross_code == 404),
            ("download writes audit", audit_count == "1"),
            ("audit timeline merges events by source (retry-safe)",
             audit_code == 200 and len(ticket_rows) >= 4
             and any(r.get("type") == "ticket.created" for r in ticket_rows)
             and {r.get("source") for r in timeline_rows}
                <= {"ticket_event", "audit_event"}
             and all(isinstance(r.get("sequence"), int) for r in ticket_rows)),
            ("offer delivered to online device", bool(dispatched.get("delivered"))),
            ("prompt reached daemon verbatim", seen_prompt == [prompt_text]),
            ("offer carries canonical workspace identity",
             bool(seen_identity)
             and all(item == workspace_identity for item in seen_identity)
             and client._workspace_guard.identity == workspace_identity),
            ("daemon executed offer once", executed.count(prompt_text) == 1),
            ("ticket COMPLETED / assignment FINISHED", state == "COMPLETED|FINISHED"),
            ("daemon journal finished after final_ack", journal1.get("state") == "finished"),
            ("online cancel delivered", bool(cancelled.get("delivered"))),
            ("cancelled end to end", state2 == "CANCELLED|CANCELLED"),
            ("daemon journal cancelled", journal2.get("state") == "cancelled"),
            ("two daemon events persisted with source_sequence",
             [r[1] for r in daemon_events] == ["1", "2"]),
            ("server ticket_sequence is consecutive",
             [int(r[0]) for r in event_rows] == list(range(1, len(event_rows) + 1))),
            ("outbox cleared after ack", outbox_left == []),
        ]
        failed = False
        for label, ok in checks:
            print(f"{'PASS' if ok else 'FAIL'}  {label}")
            failed |= not ok
        if failed:
            print("state:", state, "events:", event_rows, file=sys.stderr)
            return 1
        print("\n=== D6-2 end-to-end PASSED ===")
        return 0
    finally:
        if daemon_task is not None:
            daemon_task.cancel()
            try:
                await daemon_task
            except (asyncio.CancelledError, Exception):
                pass
        if opened:
            psql("update control.cluster_meta set dispatch_enabled = false where id;")
        r = psql(CLEANUP)
        db_ok = r.returncode == 0
        volume_ok, volume_detail = cleanup_artifact_volume(args.api_container)
        print("fixture cleanup:", "OK" if db_ok else "FAILED")
        print("artifact volume cleanup:", "OK" if volume_ok else "FAILED", volume_detail)
        if not (db_ok and volume_ok):
            # 清理失败必须让脚本非零退出，否则「15/15 PASS」会掩盖卷里残留工件。
            raise SystemExit(1)


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(main_async()))
    finally:
        try:
            from e2e_env import restore_environment

            restore_environment()
        except Exception as exc:  # noqa: BLE001 - 清理失败不能掩盖测试结论
            print(f"environment restore failed: {exc}", file=sys.stderr)
