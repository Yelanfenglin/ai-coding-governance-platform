"""Isolated initialization, daemon delivery and recovery check; --real-model opts into API use.

Run with the Agent virtual environment and PYTHONPATH=apps/agent-runtime.
This script only manages infra/control/compose.verify.yaml, never the demo stack.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import hashlib
import json
import os
import subprocess
import sys
import time
import traceback
import uuid
from pathlib import Path

import httpx
from app.cli import run_once
from app.daemon.config import DaemonConfig
from app.daemon.executor import offer_args
from app.daemon.journal import Journal
from app.daemon.workspace_guard import identity_hash
from app.daemon.ws_client import DeviceClient
from app.project_verification import ProjectVerification
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ["docker", "compose", "-f", str(ROOT / "infra/control/compose.verify.yaml")]
PG = "governance-control-verify-postgres-1"
API = "governance-control-verify-control-api-1"
BASE = "http://127.0.0.1:28090"
FIXED = (
    "def decode_temperature(raw):\n"
    "    if not isinstance(raw, int) or not 0 <= raw <= 65535:\n"
    "        raise ValueError('raw must be an unsigned 16-bit integer')\n"
    "    return (raw - 65536 if raw >= 32768 else raw) / 16\n"
)
CHECK = '''import sys
import unittest
sys.path.insert(0, sys.argv.pop())
from temperature import decode_temperature

class TemperatureCheck(unittest.TestCase):
    def test_signed_values(self):
        for raw, expected in [(0, 0), (0x0191, 25.0625), (0xFFF8, -0.5),
                              (0x8000, -2048), (0x7FFF, 2047.9375)]:
            with self.subTest(raw=raw):
                self.assertEqual(decode_temperature(raw), expected)
    def test_invalid_input(self):
        for raw in [-1, 65536]:
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                decode_temperature(raw)

unittest.main()
'''


def command(argv: list[str], *, stdin: str | None = None,
            env: dict[str, str] | None = None, timeout: int = 240) -> subprocess.CompletedProcess:
    return subprocess.run(argv, input=stdin, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", cwd=ROOT, env=env, timeout=timeout)


def sql(statement: str) -> str:
    result = command(["docker", "exec", "-i", PG, "psql", "-U", "rag", "-d", "control_verify",
                      "-At", "-v", "ON_ERROR_STOP=1"], stdin=statement)
    if result.returncode:
        raise RuntimeError(result.stderr[-1500:])
    return result.stdout.strip()


async def delivery(args: argparse.Namespace, receipt: Path, identity: dict, password: str) -> dict:
    workspace = receipt / "workspace"
    workspace.mkdir()
    (workspace / "temperature.py").write_text(
        "def decode_temperature(raw):\n    return raw / 16\n", encoding="utf-8")
    (receipt / "check_temperature.py").write_text(CHECK, encoding="utf-8")
    verification = receipt / "verification.json"
    verification.write_text(json.dumps({
        "command": ["{python}", "-B", "{config_dir}/check_temperature.py", "{workspace}"],
        "timeout": 30,
    }), encoding="utf-8")
    baseline = await ProjectVerification(verification, workspace).run(phase="baseline")
    assert not baseline["passed"], "fixture must fail before the task"

    team = identity["team_id"]
    key = Ed25519PrivateKey.generate()
    public = base64.urlsafe_b64encode(key.public_key().public_bytes_raw()).decode().rstrip("=")
    async with httpx.AsyncClient(base_url=BASE, timeout=15, trust_env=False) as http:
        async def api(method: str, path: str, body=None, expected: int = 200):
            response = await http.request(method, path, json=body)
            assert response.status_code == expected, (path, response.status_code, response.text[:500])
            return response.json()

        login = await api("POST", "/api/v1/auth/login",
                          {"email": identity["email"], "password": password})
        http.headers["X-CSRF-Token"] = login["csrf_token"]
        prefix = f"/api/v1/teams/{team}"
        project = (await api("POST", prefix + "/projects",
                             {"slug": "temperature", "name": "Temperature decoder"}, 201))["id"]
        conversation = (await api("POST", prefix + f"/projects/{project}/conversations",
                                  {"title": "Real daemon delivery"}, 201))["id"]
        code = await api("POST", prefix + "/devices/pairing-codes", {}, 201)
        paired = await api("POST", "/api/v1/devices/pair",
                           {"code": code["code"], "public_key": public,
                            "machine_label": "isolated-delivery-host"}, 201)
        device = paired["device_id"]
        binding_body = {"project_id": project, "workspace_ref": "temperature-host",
                        "workspace_identity_hash": identity_hash(workspace.resolve(), device)}
        binding_path = prefix + f"/devices/{device}/workspace-bindings"
        binding = (await api("POST", binding_path, binding_body, 201))["id"]
        assert (await api("POST", binding_path, binding_body))["id"] == binding
        # Unknown projects and conflicting identities must not alter the binding.
        await api("POST", binding_path, {**binding_body, "project_id": str(uuid.uuid4())}, 404)
        await api("POST", binding_path, {**binding_body, "workspace_identity_hash": "0" * 64}, 409)
        prompt = (
            "Fix temperature.py decode_temperature(raw). raw is an unsigned 16-bit register, "
            "but the temperature is signed two's complement with 1/16 degree resolution. "
            "0x0191 -> 25.0625, 0xFFF8 -> -0.5, 0x8000 -> -2048. "
            "Reject integers outside 0..65535 with ValueError. Only edit temperature.py. "
            "Call the host's verify_project tool before editing to reproduce the failure. "
            "Read the file, apply the fix, and call verify_project again."
        )
        ticket = (await api("POST", prefix + f"/projects/{project}/tickets", {
            "conversation_id": conversation, "idempotency_key": uuid.uuid4().hex,
            "request_hash": hashlib.sha256(prompt.encode()).hexdigest(),
            "policy_version": "delivery-check", "prompt": prompt,
        }, 201))["id"]
        ticket_path = prefix + f"/tickets/{ticket}"
        approval = await api("POST", ticket_path + "/approvals", {"action": "dispatch"}, 201)
        dispatch_body = {"device_id": device, "workspace_binding_id": binding}
        blocked = await api("POST", ticket_path + "/dispatch", dispatch_body, 409)
        assert blocked["detail"]["code"] == "approval_required"
        await api("POST", prefix + f"/approvals/{approval['id']}/decide", {"decision": "approved"})

        credentials = {}
        if args.real_model:
            from dotenv import dotenv_values

            credentials = {**dotenv_values(args.model_env), **os.environ}
            assert credentials.get("OPENAI_API_KEY") and credentials.get("OPENAI_BASE_URL"), (
                "--real-model requires OPENAI_API_KEY and OPENAI_BASE_URL")
        journal = Journal(receipt / "journal")
        config = DaemonConfig(
            ws_url=BASE.replace("http", "ws", 1) + "/ws/devices", device_id=device,
            private_key=key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                                         serialization.NoEncryption()),
            journal_dir=journal.root, workspace=workspace, verification=verification,
            model="deepseek-flash", base_url=credentials.get("OPENAI_BASE_URL", ""),
            api_key=credentials.get("OPENAI_API_KEY", ""),
        )

        async def controlled(options, *, event_sink, result_sink, **_kwargs):
            check = ProjectVerification(options.verification, workspace)
            await check.run(phase="development")
            (workspace / "temperature.py").write_text(FIXED, encoding="utf-8")
            await check.run(phase="delivery")
            event_sink({"type": "ControlledExecution", "purpose": "protocol regression"})
            result_sink({"status": "completed", "verification": check.report()}, 0)
            return 0

        def build(offer):
            options = offer_args(config, offer)
            options.thinking, options.reasoning_effort = "enabled", "high"
            options.max_steps, options.max_seconds = 12, 120
            return options

        client = DeviceClient(config, journal, runner=run_once if args.real_model else controlled,
                              args_factory=build)
        session = asyncio.create_task(client.run_forever())
        try:
            offer = await api("POST", ticket_path + "/dispatch", dispatch_body, 201)
            deadline = time.monotonic() + 180
            while True:
                detail = await api("GET", ticket_path)
                if detail["status"] in {"COMPLETED", "FAILED", "CANCELLED"}:
                    break
                assert time.monotonic() < deadline, f"delivery timed out: {detail['status']}"
                await asyncio.sleep(0.25)
            (receipt / "ticket.json").write_text(json.dumps(detail, ensure_ascii=False, indent=2),
                                                 encoding="utf-8")
            finished = [row["payload"] for row in detail["events"]
                        if row["type"] == "daemon.event" and row["payload"].get("type") == "TaskFinished"]
            error = finished[0].get("response", {}).get("error") if finished else "no TaskFinished"
            assert detail["status"] == "COMPLETED", f"{detail['status']}: {error}"
            assert len(finished) == 1 and finished[0]["exit_code"] == 0
            response = finished[0]["response"]
            verification_result = response["verification"]
            assert verification_result["status"] == "passed"
            assert verification_result["matches_delivery"]
            assert any(row["phase"] == "development" and not row["passed"]
                       and row["input_revision"] == baseline["input_revision"]
                       for row in verification_result["runs"]), "pre-edit failure was not recorded"
            if args.real_model:
                assert "verify_project" in response["tool_calls"]
                assert Path(response["delivery"]).is_file()
                assert response["usage"]["total_tokens"] > 0
            # Read the actual SSE replay through the authenticated public endpoint.
            replay = []
            async with http.stream("GET", ticket_path + "/events") as stream:
                assert stream.status_code == 200
                async for line in stream.aiter_lines():
                    if line.startswith("data: "):
                        replay.append(json.loads(line[6:]))
                        if replay[-1]["ticket_sequence"] == detail["events"][-1]["ticket_sequence"]:
                            break
            assert [r["ticket_sequence"] for r in replay] == [r["ticket_sequence"] for r in detail["events"]]
            artifacts = await api("GET", prefix + f"/artifacts?ticket_id={ticket}")
            diffs = [row for row in artifacts["artifacts"] if row["kind"] == "diff" and row["available"]]
            assert len(diffs) == 1
            raw = await http.get(prefix + f"/artifacts/{diffs[0]['id']}")
            raw.raise_for_status()
            assert hashlib.sha256(raw.content).hexdigest() == diffs[0]["sha256"]
            assert "temperature.py" in raw.text
            (receipt / "delivered.diff").write_bytes(raw.content)
            # Allow the final ACK to clear the local outbox after DB commit.
            for _ in range(40):
                if not journal.pending_controls() and not any(
                    journal.pending_events(aid) for aid in journal.outbox_assignments()
                ):
                    break
                await asyncio.sleep(0.05)
            assert journal.pending_controls() == [], "final control was not acknowledged"
            assert not any(journal.pending_events(aid) for aid in journal.outbox_assignments()), (
                "execution events were not acknowledged")
            state = sql(f"select state from control.assignments where id='{offer['assignment_id']}';")
            assert state == "FINISHED", state
            return {"ticket_id": ticket, "assignment_id": offer["assignment_id"],
                    "ticket_status": detail["status"], "assignment_state": state,
                    "sse_events": len(replay), "diff_sha256": diffs[0]["sha256"],
                    "verification": verification_result["status"],
                    "mode": "real-model" if args.real_model else "controlled",
                    "model": config.model if args.real_model else None,
                    "usage": finished[0]["response"].get("usage")}
        finally:
            session.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await session


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--real-model", action="store_true")
    parser.add_argument("--model-env", type=Path, default=ROOT / "apps/agent-runtime/.env")
    parser.add_argument("--keep-stack", action="store_true")
    parser.add_argument("--output", type=Path, default=ROOT / "output/control-delivery")
    args = parser.parse_args()
    receipt = args.output.resolve() / uuid.uuid4().hex[:12]
    receipt.mkdir(parents=True)
    report = {"receipt": str(receipt)}
    env = {**os.environ, "PYTHONNOUSERSITE": "1"}
    try:
        print("Starting isolated PostgreSQL, API and workers", flush=True)
        built = command(COMPOSE + ["build", "control-api"], env=env)
        (receipt / "build.log").write_text(built.stdout + built.stderr, encoding="utf-8")
        assert built.returncode == 0, "isolated image build failed; see build.log"
        started = command(COMPOSE + ["up", "-d", "--wait"], env=env)
        (receipt / "startup.log").write_text(started.stdout + started.stderr, encoding="utf-8")
        assert started.returncode == 0, "isolated stack startup failed; see startup.log"
        suffix = uuid.uuid4().hex[:10]
        email, password = f"delivery-{suffix}@verify.local", "Delivery-" + uuid.uuid4().hex
        bootstrap = ["docker", "exec", "-i", API, "python", "-m", "app.bootstrap",
                     "--email", email, "--org-slug", "delivery-" + suffix,
                     "--password-stdin"]
        first = command(bootstrap, stdin=password + "\n")
        assert first.returncode == 0, first.stderr
        identity = json.loads(first.stdout)
        again = command(bootstrap, stdin=password + "\n")
        assert again.returncode == 0 and json.loads(again.stdout) == identity
        wrong = command(bootstrap + ["--org-slug", "rollback-" + suffix], stdin=password + "wrong\n")
        assert wrong.returncode == 1
        assert sql(f"select count(*) from control.organizations where slug='rollback-{suffix}';") == "0"
        print("[PASS] initialization, idempotent rerun and wrong-password rollback", flush=True)
        # Only this disposable stack trusts its newly initialized incarnation.
        env["CONTROL_VERIFY_EXPECTED_INCARNATION"] = identity["incarnation_id"]
        restarted = command(COMPOSE + ["up", "-d", "--wait"], env=env)
        assert restarted.returncode == 0, restarted.stderr[-1500:]
        sql("update control.cluster_meta set dispatch_enabled=true where id;")
        identity["email"] = email
        report["delivery"] = asyncio.run(delivery(args, receipt, identity, password))
        print("[PASS] login, project, pairing, binding, approval, host check, SSE, diff and terminal ACK",
              flush=True)
        recovery = command([sys.executable, str(ROOT / "scripts/verify_recovery.py"),
                            "--base-url", BASE, "--ws-url", BASE.replace("http", "ws", 1) + "/ws/devices",
                            "--pg-container", PG, "--api-container", API, "--db", "control_verify"],
                           env=env)
        (receipt / "recovery.log").write_text(recovery.stdout + recovery.stderr, encoding="utf-8")
        assert recovery.returncode == 0, (recovery.stdout + recovery.stderr)[-2000:]
        print(recovery.stdout.strip(), flush=True)
        report["passed"] = True
        return 0
    except Exception as exc:  # noqa: BLE001 - retain bounded verification evidence
        report.update(passed=False, error=str(exc))
        (receipt / "failure.log").write_text(traceback.format_exc(), encoding="utf-8")
        print(f"[FAIL] {exc}", file=sys.stderr)
        return 1
    finally:
        (receipt / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2),
                                             encoding="utf-8")
        with contextlib.suppress(Exception):
            sql("update control.cluster_meta set dispatch_enabled=false where id;")
        if not args.keep_stack:
            command(COMPOSE + ["down", "--volumes"], env=env)
        print(f"Evidence: {receipt}", flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
