"""Real daemon protocol checks with deterministic host work and no model requests."""

from __future__ import annotations

import asyncio
import base64
import collections
import contextlib
import hashlib
import json
import subprocess
import time
import uuid

import httpx
import websockets
from app.daemon.config import DaemonConfig
from app.daemon.executor import offer_args
from app.daemon.journal import Journal
from app.daemon.workspace_guard import identity_hash
from app.daemon.ws_client import DeviceClient
from app.project_verification import ProjectVerification
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from k8s_harness import Harness, parse_watch, pod_ready

FIXED = (
    "def decode_temperature(raw):\n"
    "    if not isinstance(raw, int) or not 0 <= raw <= 65535:\n"
    "        raise ValueError('raw must be an unsigned 16-bit integer')\n"
    "    return (raw - 65536 if raw >= 32768 else raw) / 16\n"
)
CHECK = """import sys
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
"""

SEND = """import asyncio,json,os,sys
from app.registry import DeviceRegistry
data=json.load(sys.stdin)
async def main():
    registry=DeviceRegistry()
    await registry.start(os.environ["CONTROL_DEVICE_ROUTING_REDIS_URL"],
                         os.environ["CONTROL_DEVICE_ROUTING_NAMESPACE"])
    try:
        print(json.dumps({"delivered":await registry.send(data["device"],data["frame"])}))
    finally:
        await registry.stop()
asyncio.run(main())"""


async def until(predicate, timeout=45):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.05)


def stop_process(process):
    if process.poll() is None:
        process.terminate()
    process.wait(timeout=10)


async def check_device(h: Harness, mode: str) -> dict:
    assert mode in {"routing", "kill", "finish", "deadline"}
    phase = h.private / mode
    phase.mkdir()
    workspace = phase / "workspace"
    workspace.mkdir()
    target = workspace / "temperature.py"
    target.write_text("def decode_temperature(raw):\n    return raw / 16\n", encoding="utf-8")
    (phase / "check_temperature.py").write_text(CHECK, encoding="utf-8")
    verification = phase / "verification.json"
    verification.write_text(
        json.dumps(
            {
                "command": ["{python}", "-B", "{config_dir}/check_temperature.py", "{workspace}"],
                "timeout": 30,
            }
        ),
        encoding="utf-8",
    )
    assert not (await ProjectVerification(verification, workspace).run(phase="baseline"))["passed"]
    await until(lambda: len([pod for pod in h.pods("control-api") if pod_ready(pod)]) == 2)
    initial = [pod for pod in h.pods("control-api") if pod_ready(pod)]
    assert len(initial) == 2
    pod_a, pod_b = (pod["metadata"]["name"] for pod in initial)
    key = Ed25519PrivateKey.generate()
    public = base64.urlsafe_b64encode(key.public_key().public_bytes_raw()).decode().rstrip("=")
    with contextlib.ExitStack() as stack:
        base_a = stack.enter_context(h.forward("pod/" + pod_a, 8090, mode + "-A"))
        base_b = stack.enter_context(h.forward("pod/" + pod_b, 8090, mode + "-B"))
        async with httpx.AsyncClient(base_url=base_b, trust_env=False, timeout=15) as http:

            async def api(method, path, body=None, expected=200):
                response = await http.request(method, path, json=body)
                assert response.status_code == expected, (
                    path,
                    response.status_code,
                    response.text[:400],
                )
                return response.json()

            login = await api("POST", "/api/v1/auth/login", h.credentials)
            http.headers["X-CSRF-Token"] = login["csrf_token"]
            me = await api("GET", "/api/v1/auth/me")
            prefix = "/api/v1/teams/" + me["teams"][0]["id"]
            project = (
                await api(
                    "POST",
                    prefix + "/projects",
                    {
                        "slug": mode + "-" + uuid.uuid4().hex[:10],
                        "name": "K8s " + mode,
                    },
                    201,
                )
            )["id"]
            conversation = (
                await api(
                    "POST",
                    prefix + f"/projects/{project}/conversations",
                    {"title": "Controlled host delivery"},
                    201,
                )
            )["id"]
            pairing = await api("POST", prefix + "/devices/pairing-codes", {}, 201)
            device = (
                await api(
                    "POST",
                    "/api/v1/devices/pair",
                    {
                        "code": pairing["code"],
                        "public_key": public,
                        "machine_label": "k8s-ci-host",
                    },
                    201,
                )
            )["device_id"]
            binding = (
                await api(
                    "POST",
                    prefix + f"/devices/{device}/workspace-bindings",
                    {
                        "project_id": project,
                        "workspace_ref": mode,
                        "workspace_identity_hash": identity_hash(workspace.resolve(), device),
                    },
                    201,
                )
            )["id"]
            config = DaemonConfig(
                ws_url=base_a.replace("http", "ws", 1) + "/ws/devices",
                device_id=device,
                private_key=key.private_bytes(
                    serialization.Encoding.Raw,
                    serialization.PrivateFormat.Raw,
                    serialization.NoEncryption(),
                ),
                journal_dir=phase / "journal",
                workspace=workspace,
                verification=verification,
            )
            journal = Journal(config.journal_dir)
            offers = collections.defaultdict(list)
            starts = collections.Counter()
            started = collections.defaultdict(asyncio.Event)
            release = collections.defaultdict(asyncio.Event)
            stopped = set()
            connections = []
            goaway = asyncio.Event()
            goaway_frames = []
            endpoint = {"url": config.ws_url, "pod": pod_a}

            class TracedSocket:
                def __init__(self, inner):
                    self.inner = inner

                def __getattr__(self, name):
                    return getattr(self.inner, name)

                def __aiter__(self):
                    return self.frames()

                async def frames(self):
                    async for raw in self.inner:
                        frame = json.loads(raw)
                        if frame.get("type") == "offer":
                            offers[frame["assignment_id"]].append(frame)
                        if frame.get("type") == "goaway":
                            goaway_frames.append(frame)
                            goaway.set()
                        yield raw

            @contextlib.asynccontextmanager
            async def connect(_url):
                chosen = dict(endpoint)
                async with websockets.connect(chosen["url"]) as wire:
                    connections.append({"pod": chosen["pod"], "at": time.time()})
                    yield TracedSocket(wire)

            def args_factory(offer):
                args = offer_args(config, offer)
                args._assignment_id = offer["assignment_id"]
                return args

            async def controlled(options, *, event_sink, result_sink, cancel_event, **_kwargs):
                aid = options._assignment_id
                starts[aid] += 1
                started[aid].set()
                try:
                    while not release[aid].is_set() and not cancel_event.is_set():
                        await asyncio.sleep(0.05)
                    if cancel_event.is_set():
                        result_sink({"status": "cancelled"}, 130)
                        return 130
                    target.write_text(FIXED, encoding="utf-8")
                    check = ProjectVerification(verification, workspace)
                    assert (await check.run(phase="delivery"))["passed"]
                    event_sink({"type": "ControlledExecution", "phase": mode})
                    result_sink({"status": "completed", "verification": check.report()}, 0)
                    return 0
                except asyncio.CancelledError:
                    stopped.add(aid)
                    raise

            client = DeviceClient(
                config, journal, runner=controlled, args_factory=args_factory, connect=connect
            )
            daemon = asyncio.create_task(client.run_forever())

            async def ticket(label):
                return (
                    await api(
                        "POST",
                        prefix + f"/projects/{project}/tickets",
                        {
                            "conversation_id": conversation,
                            "idempotency_key": uuid.uuid4().hex,
                            "request_hash": hashlib.sha256(label.encode()).hexdigest(),
                            "policy_version": "k8s-ci",
                            "prompt": label,
                        },
                        201,
                    )
                )["id"]

            async def terminal(ticket_id, expected):
                async with asyncio.timeout(75):
                    while True:
                        detail = await api("GET", prefix + f"/tickets/{ticket_id}")
                        if detail["status"] in {"COMPLETED", "FAILED", "CANCELLED"}:
                            assert detail["status"] == expected, detail
                            return detail
                        await asyncio.sleep(0.15)

            async def send(frame):
                text = await asyncio.to_thread(
                    h.kube,
                    "exec",
                    "-i",
                    pod_b,
                    "--",
                    "python",
                    "-c",
                    SEND,
                    stdin=json.dumps({"device": device, "frame": frame}),
                )
                return json.loads(text)["delivered"]

            processes = []
            try:
                await until(lambda: client.hello_ack is not None)
                item = await ticket("Verify " + mode + " with controlled host work")
                dispatch = {"device_id": device, "workspace_binding_id": binding}
                offered = await api("POST", prefix + f"/tickets/{item}/dispatch", dispatch, 201)
                aid = offered["assignment_id"]
                assert offered["delivered"] is True
                await asyncio.wait_for(started[aid].wait(), timeout=15)
                state = h.sql(f"select state from control.assignments where id='{uuid.UUID(aid)}'")
                assert state in {"CLAIMED", "RUNNING"}
                result = {
                    "mode": mode,
                    "ticket_id": item,
                    "assignment_id": aid,
                    "active_at_injection": state,
                    "model_calls": 0,
                }
                if mode == "routing":
                    for _ in range(3):
                        assert await send(offers[aid][0])
                    await until(lambda: len(offers[aid]) == 4)
                    assert starts[aid] == 1
                    release[aid].set()
                elif mode == "kill":
                    endpoint.update(url=base_b.replace("http", "ws", 1) + "/ws/devices", pod=pod_b)
                    owner = next(
                        pod for pod in h.pods("control-api") if pod["metadata"]["name"] == pod_a
                    )
                    runtime_id = owner["status"]["containerStatuses"][0]["containerID"]
                    assert runtime_id.startswith("containerd://"), runtime_id
                    node = owner["spec"]["nodeName"]
                    assert node == h.cluster + "-control-plane"
                    # PID 1 ignores unhandled signals from its own PID namespace.
                    # Signal the exact task through the kind node's containerd instead.
                    h.run(
                        [
                            "docker",
                            "exec",
                            node,
                            "ctr",
                            "--namespace",
                            "k8s.io",
                            "tasks",
                            "kill",
                            "--signal",
                            "SIGKILL",
                            runtime_id.removeprefix("containerd://"),
                        ]
                    )
                    await until(lambda: any(row["pod"] == pod_b for row in connections))
                else:
                    for suffix, command in (
                        ("old-pod.log", ["logs", pod_a, "--follow", "--timestamps"]),
                        (
                            "pod-watch.json",
                            ["get", "pod", pod_a, "--watch", "--output-watch-events", "-o", "json"],
                        ),
                    ):
                        path = h.logs / (mode + "-" + suffix)
                        stream = stack.enter_context(path.open("w", encoding="utf-8"))
                        process = subprocess.Popen(
                            [
                                h.args.kubectl,
                                "--kubeconfig",
                                str(h.kubeconfig),
                                "-n",
                                "embedded-control-lab",
                                *command,
                            ],
                            stdout=stream,
                            stderr=subprocess.DEVNULL,
                        )
                        processes.append((process, stream))
                    endpoint.update(url=base_b.replace("http", "ws", 1) + "/ws/devices", pod=pod_b)
                    h.kube("delete", "pod", pod_a, "--wait=false")
                    await asyncio.wait_for(goaway.wait(), timeout=20)
                    assert goaway_frames[0]["drain_timeout_seconds"] == 30
                    async with httpx.AsyncClient(trust_env=False, timeout=5) as direct:
                        response = await direct.get(base_a + "/health/ready")
                        assert response.status_code == 503
                        assert response.json()["reason"] == "server_draining"
                        assert (await direct.get(base_b + "/health/ready")).status_code == 200
                    assert (
                        h.sql("select draining::text from control.cluster_meta where id") == "false"
                    )
                    assert not await send(offers[aid][0]), "draining owner accepted a new offer"
                    if mode == "finish":
                        release[aid].set()

                expected = "FAILED" if mode in {"kill", "deadline"} else "COMPLETED"
                detail = await terminal(item, expected)
                await until(lambda: not journal.pending_controls())
                assert starts[aid] == 1
                if mode in {"kill", "deadline"}:
                    assert aid in stopped
                    await until(lambda: any(row["pod"] == pod_b for row in connections))
                if mode == "kill":
                    assert not goaway.is_set(), "abrupt deletion unexpectedly drained"
                    retry = await api("POST", prefix + f"/tickets/{item}/retry", {}, 201)
                    retry_id = retry["assignment_id"]
                    assert retry["attempt_no"] == retry["lease_epoch"] == 2
                    assert retry_id != aid
                    await asyncio.wait_for(started[retry_id].wait(), timeout=15)
                    release[retry_id].set()
                    detail = await terminal(item, "COMPLETED")
                    await until(lambda: not journal.pending_controls())
                    assert starts[retry_id] == 1
                    result["explicit_retry_completed"] = True
                if detail["status"] == "COMPLETED":
                    finished = [
                        row
                        for row in detail["events"]
                        if row["type"] == "daemon.event"
                        and row["payload"].get("type") == "TaskFinished"
                    ]
                    assert len(finished) == 1
                    assert finished[0]["payload"]["response"]["verification"]["status"] == "passed"
                    artifacts = await api("GET", prefix + f"/artifacts?ticket_id={item}")
                    diffs = [
                        row
                        for row in artifacts["artifacts"]
                        if row["kind"] == "diff" and row["available"]
                    ]
                    assert len(diffs) == 1
                    raw = await http.get(prefix + f"/artifacts/{diffs[0]['id']}")
                    assert raw.status_code == 200
                    assert hashlib.sha256(raw.content).hexdigest() == diffs[0]["sha256"]
                    assert "temperature.py" in raw.text
                    result["host_check_and_diff_verified"] = True
                if mode == "routing":
                    cancel_ticket = await ticket("Cross-replica cancellation")
                    cancel_offer = await api(
                        "POST", prefix + f"/tickets/{cancel_ticket}/dispatch", dispatch, 201
                    )
                    cancel_id = cancel_offer["assignment_id"]
                    await asyncio.wait_for(started[cancel_id].wait(), timeout=15)
                    cancelled = await api(
                        "POST",
                        prefix + f"/tickets/{cancel_ticket}/cancel",
                        {"reason": "CI cancellation"},
                    )
                    assert cancelled["delivered"] is True
                    await terminal(cancel_ticket, "CANCELLED")
                    await until(lambda: not journal.pending_controls())
                    assert starts[cancel_id] == 1
                    result.update(
                        duplicate_offers=3,
                        initial_assignment_executions=1,
                        cross_replica_cancel=True,
                    )
                assert not any(journal.pending_events(key) for key in journal.outbox_assignments())
                if processes:
                    await asyncio.to_thread(h.rollout, "deployment/control-api")
                    await until(
                        lambda: all(
                            pod["metadata"]["name"] != pod_a for pod in h.pods("control-api")
                        )
                    )
                    for process, stream in processes:
                        stop_process(process)
                        stream.flush()
                    events = parse_watch(h.logs / (mode + "-pod-watch.json"))
                    terminated = [
                        row["state"]["terminated"]
                        for event in events
                        for row in event["object"].get("status", {}).get("containerStatuses", [])
                        if "terminated" in row.get("state", {})
                    ]
                    assert terminated and terminated[-1]["exitCode"] == 0, terminated
                    logs = (h.logs / (mode + "-old-pod.log")).read_text(encoding="utf-8")
                    assert "Finished server process" in logs and "device drain started:" in logs
                    if mode == "deadline":
                        assert "device drain deadline reached" in logs
                    result.update(
                        goaway=True,
                        drain_ready_status=503,
                        peer_ready_status=200,
                        new_offers_rejected=True,
                        container_exit=terminated[-1],
                    )
                else:
                    await asyncio.to_thread(h.rollout, "deployment/control-api")
                if mode == "kill":
                    owner = next(
                        pod for pod in h.pods("control-api") if pod["metadata"]["name"] == pod_a
                    )
                    exit_status = owner["status"]["containerStatuses"][0]["lastState"]["terminated"]
                    assert exit_status["exitCode"] == 137, exit_status
                    result["container_crash"] = exit_status
                result.update(
                    status=detail["status"],
                    executions=dict(starts),
                    connections=connections,
                    pending_controls=0,
                    pending_events=0,
                )
                h.save("logs/" + mode + "-result.json", result)
                return result
            finally:
                daemon.cancel()
                await asyncio.gather(daemon, return_exceptions=True)
                for process, _stream in processes:
                    stop_process(process)
