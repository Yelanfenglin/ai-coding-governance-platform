"""A0b PITR 演练：库内 incarnation 回滚、库外期望值不变 -> 门禁必须全面 fail-closed。

演练步骤（真实容器 + 真实 PG + 真实应用代码）：
  1. 固定外部 CONTROL_EXPECTED_INCARNATION（不随 PG 回滚），并开闸；
  2. 模拟 PITR：把 cluster_meta.incarnation_id 改成一个旧快照值；
  3. 验证 ready=false、dispatch_gate 拒绝、claim 4409、HTTP dispatch 409；
  4. 恢复 incarnation，验证门禁重新允许（随机 ticket 落到 404 而不是 409）；
  5. finally 恢复全部状态，清理 fixture。

运行：
    PYTHONPATH=apps/agent-runtime apps/agent-runtime/.venv/Scripts/python.exe \
        scripts/verify_a0b_pitr.py
"""

from __future__ import annotations

import base64
import json
import os
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from verify_d6_e2e import CLEANUP as _E2E_CLEANUP
from verify_d6_e2e import post_json

PASSWORD = "PITR#2026"
ORG_SLUG = "a0a-a0bpit-verify"
TEAM_SLUG = "a0bpit-a"
EMAIL = "a0a-a0bpit-admin@example.com"
ROOT = Path(__file__).resolve().parents[1]
CLEANUP = _E2E_CLEANUP.replace("d6e", "a0bpit")
API = "embedded-ai-coding-control-api-1"
PG = "embedded-ai-coding-postgres-1"
BASE = "http://127.0.0.1:8090"

GATE_PROBE = """
import asyncio
from app.db import SessionLocal, set_app_role
from app.dispatch_gate import evaluate_dispatch_gate
async def main():
    async with SessionLocal() as s:
        await set_app_role(s)
        g = await evaluate_dispatch_gate(s)
        print(f"{str(g.allowed).lower()}|{g.reason}")
asyncio.run(main())
"""

def claim_probe(device_id: str) -> str:
    """用带 active team grant 的真实设备探测：claim 必须先过门禁再查 assignment。

    全零 device_id 会先被 team_for_device 判 4403，根本走不到门禁，测不到东西。
    """
    return f"""
import asyncio
from app.db import SessionLocal, set_app_role
from app.dispatch_service import claim_assignment
async def main():
    async with SessionLocal() as s:
        await set_app_role(s)
        r = await claim_assignment(
            s, device_id='{device_id}',
            assignment_id='00000000-0000-0000-0000-000000000000', lease_epoch=1)
        print(f"{{r.get('code')}}|{{str(r.get('ok')).lower()}}")
asyncio.run(main())
"""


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


def docker_py(code: str) -> str:
    result = subprocess.run(
        ["docker", "exec", "-i", API, "python", "-c", code],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
    if result.returncode:
        raise RuntimeError(f"probe failed: {(result.stdout + result.stderr)[-500:]}")
    return result.stdout.strip().splitlines()[-1]


def get_json(path: str) -> tuple[int, dict]:
    request = urllib.request.Request(BASE + path, method="GET")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=10) as response:
            return response.status, json.loads(response.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode() or "{}")


def container_env(name: str) -> str:
    raw = subprocess.run(
        ["docker", "inspect", "-f", "{{json .Config.Env}}", API],
        capture_output=True, text=True, timeout=60).stdout.strip()
    prefix = name + "="
    return next((item[len(prefix):] for item in json.loads(raw)
                 if item.startswith(prefix)), "")


def wait_healthy() -> str:
    state = ""
    for _ in range(30):
        state = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Health.Status}}", API],
            capture_output=True, text=True, timeout=60).stdout.strip()
        if state == "healthy":
            break
        time.sleep(2)
    return state


def main() -> int:
    org, team, user, device = (str(uuid.uuid4()) for _ in range(4))
    random_ticket = str(uuid.uuid4())
    public_key = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")
    original = psql("select incarnation_id from control.cluster_meta where id", tuples=True)
    expected = container_env("CONTROL_EXPECTED_INCARNATION")
    if not expected:
        # 外部期望值必须由部署侧注入；演练里把它固定为当前值再重建容器。
        env = {**os.environ, "CONTROL_EXPECTED_INCARNATION": original}
        subprocess.run(["docker", "compose", "up", "-d", "control-api"],
                       cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=180)
        wait_healthy()
        expected = container_env("CONTROL_EXPECTED_INCARNATION")
    if expected != original:
        print("expected incarnation != current DB value; run verify_d6_e2e.py first "
              "or set CONTROL_EXPECTED_INCARNATION explicitly", file=sys.stderr)
        return 1

    rolled_back = str(uuid.uuid4())
    try:
        psql(CLEANUP)
        phash = subprocess.run(
            ["docker", "exec", "-i", API, "python", "-c",
             f"from app.security import hash_password; print(hash_password({PASSWORD!r}))"],
            capture_output=True, text=True, timeout=60).stdout.strip()
        psql(f"""
insert into control.organizations (id, slug, name) values ('{org}','{ORG_SLUG}','PITR Verify');
insert into control.teams (id, org_id, slug, name) values ('{team}','{org}','{TEAM_SLUG}','PITR Team');
insert into control.users (id, email, password_hash, display_name)
  values ('{user}','{EMAIL}','{phash}','pitr');
insert into control.team_memberships (team_id, user_id, role) values ('{team}','{user}','admin');
insert into control.devices (id, owner_id, machine_label, public_key)
  values ('{device}','{user}','a0bpit-device','{public_key}');
insert into control.device_team_grants (team_id, device_id, granted_by)
  values ('{team}','{device}','{user}');
""")
        import http.cookiejar

        jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(jar))
        login = urllib.request.Request(
            BASE + "/api/v1/auth/login",
            data=json.dumps({"email": EMAIL, "password": PASSWORD}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        with opener.open(login, timeout=10) as response:
            response.read()
        cookie = "; ".join(f"{c.name}={c.value}" for c in jar)

        psql("update control.cluster_meta set dispatch_enabled = true, "
             "draining = false where id;")
        baseline_ready = get_json("/health/ready")
        baseline_gate = docker_py(GATE_PROBE)

        # --- 模拟 PITR：库内 incarnation 被回滚，库外期望值保持不变 ---
        psql(f"update control.cluster_meta set incarnation_id = '{rolled_back}' where id;")
        rolled_ready = get_json("/health/ready")
        rolled_gate = docker_py(GATE_PROBE)
        rolled_claim = docker_py(claim_probe(device))
        rolled_dispatch = post_json(
            BASE, f"/api/v1/teams/{team}/tickets/{random_ticket}/dispatch",
            {"device_id": str(uuid.uuid4()),
             "workspace_binding_id": str(uuid.uuid4())}, cookie)

        # --- 恢复 ---
        psql(f"update control.cluster_meta set incarnation_id = '{original}' where id;")
        restored_ready = get_json("/health/ready")
        restored_gate = docker_py(GATE_PROBE)
        restored_dispatch = post_json(
            BASE, f"/api/v1/teams/{team}/tickets/{random_ticket}/dispatch",
            {"device_id": str(uuid.uuid4()),
             "workspace_binding_id": str(uuid.uuid4())}, cookie)

        checks = [
            ("baseline: ready and gate allowed",
             baseline_ready[0] == 200 and baseline_ready[1].get("ready") is True
             and baseline_gate == "true|None"),
            ("PITR: ready=false with incarnation_mismatch",
             rolled_ready[1].get("ready") is False
             and rolled_ready[1].get("reason") == "incarnation_mismatch"),
            ("PITR: dispatch_gate rejects with incarnation_mismatch",
             rolled_gate == "false|incarnation_mismatch"),
            ("PITR: claim is rejected 4409", rolled_claim == "4409|false"),
            ("PITR: HTTP dispatch 409 dispatch_blocked",
             rolled_dispatch[0] == 409
             and rolled_dispatch[1].get("detail", {}).get("reason")
             == "incarnation_mismatch"),
            ("restore: ready=true and gate allowed",
             restored_ready[1].get("ready") is True
             and restored_gate == "true|None"),
            ("restore: dispatch passes gate (404 ticket not found)",
             restored_dispatch[0] == 404),
            ("external expectation never written to PG",
             container_env("CONTROL_EXPECTED_INCARNATION") == expected),
        ]
        failed = False
        for label, ok in checks:
            print(f"{'PASS' if ok else 'FAIL'}  {label}")
            failed |= not ok
        if failed:
            print("diagnostics:", baseline_gate, rolled_ready, rolled_gate,
                  rolled_claim, rolled_dispatch, restored_gate,
                  restored_dispatch, file=sys.stderr)
            return 1
        print("\n=== A0b PITR drill PASSED ===")
        return 0
    finally:
        psql(f"update control.cluster_meta set incarnation_id = '{original}', "
             "dispatch_enabled = false, draining = false where id;")
        try:
            psql(CLEANUP)
            print("fixture cleanup: OK")
        except RuntimeError as exc:
            print("fixture cleanup: FAILED", exc, file=sys.stderr)
            raise SystemExit(1) from exc


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    finally:
        try:
            from e2e_env import restore_environment

            restore_environment()
        except Exception as exc:  # noqa: BLE001 - 清理失败不能掩盖测试结论
            print(f"environment restore failed: {exc}", file=sys.stderr)
