from __future__ import annotations

import argparse
import asyncio
import json
import secrets
import uuid
from dataclasses import replace
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.daemon.config import DaemonConfig
from app.daemon.journal import Journal
from app.daemon.protocol import CLIENT_CAPABILITIES, PROTOCOL_VERSION
from app.daemon.workspace_guard import WorkspaceGuard
from app.daemon.ws_client import DeviceClient, _b64url, _b64url_decode


class FakeSocket:
    def __init__(self, frames: list[dict] | None = None) -> None:
        self.frames = list(frames or [])
        self.sent: list[dict] = []
        self.closed: tuple[int, str] | None = None

    async def recv(self) -> str:
        return json.dumps(self.frames.pop(0))

    async def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = (code, reason)

    def __aiter__(self) -> FakeSocket:
        return self

    async def __anext__(self) -> str:
        if not self.frames:
            raise StopAsyncIteration
        return json.dumps(self.frames.pop(0))

    async def __aenter__(self) -> FakeSocket:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None


def _client(tmp_path: Path) -> tuple[DeviceClient, FakeSocket]:
    private = Ed25519PrivateKey.generate()
    config = DaemonConfig(
        ws_url="ws://test.invalid/ws/devices",
        device_id=str(uuid.uuid4()),
        private_key=private.private_bytes_raw(),
        journal_dir=tmp_path,
        workspace=tmp_path,
    )
    client = DeviceClient(
        config,
        Journal(tmp_path),
        runner=lambda *a, **k: None,  # 被每个用例覆盖
        args_factory=lambda offer: argparse.Namespace(question=offer.get("prompt", "")),
    )
    return client, FakeSocket()


def _offer(client: DeviceClient, **overrides) -> dict:
    """构造带 canonical 工作区身份的 offer；A0b 之后缺身份会被 daemon 拒绝执行。"""
    payload = {
        "assignment_id": "a-1", "lease_epoch": 1, "prompt": "p",
        "workspace_identity_hash": client._workspace_guard.identity,
    }
    payload.update(overrides)
    return payload


async def test_handshake_signs_fixed_length_payload(tmp_path: Path) -> None:
    client, ws = _client(tmp_path)
    server_nonce = _b64url(secrets.token_bytes(32))
    ws.frames = [
        {"type": "challenge", "server_nonce": server_nonce, "expires_in": 10},
        {"type": "hello_ack", "device_id": client.config.device_id, "heartbeat_interval": 20},
    ]
    ack = await client._handshake(ws)
    assert ack["type"] == "hello_ack"

    hello = ws.sent[0]
    assert hello["type"] == "hello" and hello["device_id"] == client.config.device_id
    payload = (
        _b64url_decode(server_nonce)
        + _b64url_decode(hello["client_nonce"])
        + uuid.UUID(client.config.device_id).bytes
    )
    public = Ed25519PrivateKey.from_private_bytes(client.config.private_key).public_key()
    public.verify(_b64url_decode(hello["signature"]), payload)  # 不抛异常即通过


async def test_handle_offer_runs_claim_execute_ack_final(tmp_path: Path) -> None:
    client, ws = _client(tmp_path)
    replies = {
        "claim": {"type": "claim_ack", "assignment_id": "a-1", "already": False},
        "ack": {"type": "ack_ack", "assignment_id": "a-1", "ticket_sequences": [1, 2]},
        "assignment.final": {"type": "final_ack", "assignment_id": "a-1",
                             "status": "COMPLETED"},
    }

    async def fake_request(_ws, payload, _key):
        ws.sent.append(payload)
        return replies[payload["type"]]

    async def runner(_args, *, event_sink=None, **_kwargs):
        event_sink({"step": 1})
        event_sink({"step": 2})
        return 0

    client._request = fake_request  # type: ignore[method-assign]
    client._runner = runner

    await client._handle_offer(ws, _offer(client))

    assert [p["type"] for p in ws.sent] == ["claim", "ack", "assignment.final"]
    assert ws.sent[1]["events"][0]["sequence"] == 1
    record = client.journal.load("a-1")
    assert record["state"] == "finished" and record["exit_code"] == 0
    # 服务端 ack 后 outbox 必须清空
    assert client.journal.pending_events("a-1") == []


async def test_duplicate_offer_is_deduplicated(tmp_path: Path) -> None:
    client, ws = _client(tmp_path)
    sent: list[dict] = []
    runs = [0]

    async def fake_request(_ws, payload, _key):
        sent.append(payload)
        if payload["type"] == "claim":
            return {"type": "claim_ack", "assignment_id": "a-1", "already": True}
        return {"type": "final_ack", "assignment_id": "a-1"}

    async def runner(_args, **_kwargs):
        runs[0] += 1
        return 0

    client._request = fake_request  # type: ignore[method-assign]
    client._runner = runner
    offer = _offer(client)

    await asyncio.gather(
        client._handle_offer(ws, offer),
        client._handle_offer(ws, offer),
    )
    assert [p["type"] for p in sent].count("claim") == 1
    assert runs == [1], "同一 assignment 并发 offer 只能执行一次"
    assert len(list((tmp_path / "assignments").glob("*.json"))) == 1


async def test_cancel_request_sets_event(tmp_path: Path) -> None:
    client, ws = _client(tmp_path)
    client.journal.record_offer(_offer(client))
    ws.frames = [{"type": "cancel.request", "assignment_id": "a-1"}]
    event = asyncio.Event()
    client._cancel_events["a-1"] = event
    await client._receive_loop(ws)
    await asyncio.gather(*client._tasks)
    assert event.is_set()


async def test_flush_outbox_resends_and_clears(tmp_path: Path) -> None:
    client, ws = _client(tmp_path)
    client.journal.record_offer({"assignment_id": "a-1", "lease_epoch": 1})
    client.journal.enqueue_event("a-1", {"event_id": "e1", "sequence": 1, "type": "x"})

    async def fake_request(_ws, payload, _key):
        ws.sent.append(payload)
        return {"type": "ack_ack", "assignment_id": "a-1", "ticket_sequences": [1]}

    client._request = fake_request  # type: ignore[method-assign]
    await client._flush_outbox(ws)
    assert ws.sent[0]["type"] == "ack"
    assert client.journal.pending_events("a-1") == []


async def test_flush_outbox_resends_events_for_terminal_assignment(tmp_path: Path) -> None:
    """P1-4 回归：执行结束后 journal 已 finished，未 ack 的事件仍须补发。"""
    client, ws = _client(tmp_path)
    client.journal.record_offer({"assignment_id": "a-1", "lease_epoch": 3})
    client.journal.mark("a-1", "finished", exit_code=0)  # 已终态，不再属于 pending()
    client.journal.enqueue_event("a-1", {"event_id": "e1", "sequence": 1, "type": "x"})
    assert client.journal.pending() == []  # 确认状态已收敛
    assert client.journal.outbox_assignments() == ["a-1"]

    async def fake_request(_ws, payload, _key):
        ws.sent.append(payload)
        return {"type": "ack_ack", "assignment_id": "a-1", "ticket_sequences": [1]}

    client._request = fake_request  # type: ignore[method-assign]
    await client._flush_outbox(ws)
    assert any(p.get("type") == "ack" for p in ws.sent), ws.sent
    assert client.journal.pending_events("a-1") == []


async def test_negative_artifact_upload_failure_forces_failed_final(tmp_path: Path) -> None:
    """复现项 5：diff 上传失败不得继续发 `succeeded=true` 的 final。"""
    client, ws = _client(tmp_path)
    # journal 与 workspace 分离，确保执行后确实产生 diff、触发上传路径。
    workspace = tmp_path / "ws"
    workspace.mkdir()
    client.journal = Journal(tmp_path / "journal")
    client.config = replace(client.config, workspace=workspace)

    replies = {
        "claim": {"type": "claim_ack", "assignment_id": "a-1", "already": False},
        "artifact.upload": {"type": "error", "assignment_id": "a-1",
                            "code": 4400, "detail": "rejected"},
        "ack": {"type": "ack_ack", "assignment_id": "a-1", "ticket_sequences": [1]},
        "assignment.final": {"type": "final_ack", "assignment_id": "a-1",
                             "status": "FAILED"},
    }

    async def fake_request(_ws, payload, _key):
        ws.sent.append(payload)
        return replies[payload["type"]]

    async def runner(_args, *, event_sink=None, **_kwargs):
        (workspace / "new.py").write_text("print('x')\n", encoding="utf-8")
        event_sink({"step": 1})
        return 0

    client._request = fake_request  # type: ignore[method-assign]
    client._runner = runner

    await client._handle_offer(ws, _offer(client))

    finals = [p for p in ws.sent if p["type"] == "assignment.final"]
    assert len(finals) == 1
    assert finals[0]["succeeded"] is False
    assert finals[0]["summary"]["problems"] == ["artifact_upload_failed"]
    # 失败时重试一次，共两次上传尝试
    assert sum(p["type"] == "artifact.upload" for p in ws.sent) == 2
    assert client.journal.load("a-1")["state"] == "failed"


async def test_negative_event_ack_failure_also_forces_failed_final(tmp_path: Path) -> None:
    client, ws = _client(tmp_path)
    replies = {
        "claim": {"type": "claim_ack", "assignment_id": "a-1", "already": False},
        "ack": {"type": "error", "assignment_id": "a-1", "code": 409},
        "assignment.final": {"type": "final_ack", "assignment_id": "a-1",
                             "status": "FAILED"},
    }

    async def fake_request(_ws, payload, _key):
        ws.sent.append(payload)
        return replies[payload["type"]]

    async def runner(_args, *, event_sink=None, **_kwargs):
        event_sink({"step": 1})
        return 0

    client._request = fake_request  # type: ignore[method-assign]
    client._runner = runner

    await client._handle_offer(ws, _offer(client))

    final = next(p for p in ws.sent if p["type"] == "assignment.final")
    assert final["succeeded"] is False
    assert final["summary"]["problems"] == ["event_ack_failed"]


async def test_cancel_switches_final_to_cancel_ack(tmp_path: Path) -> None:
    client, ws = _client(tmp_path)
    replies = {
        "claim": {"type": "claim_ack", "assignment_id": "a-1"},
        "ack": {"type": "ack_ack", "assignment_id": "a-1", "ticket_sequences": [1]},
        "cancel_ack": {"type": "cancel_ack", "assignment_id": "a-1", "ok": True},
    }

    async def fake_request(_ws, payload, _key):
        ws.sent.append(payload)
        return replies[payload["type"]]

    async def runner(_args, *, cancel_event=None, event_sink=None, **_kwargs):
        cancel_event.set()  # 模拟执行中收到 cancel.request
        event_sink({"step": "partial"})
        return 130

    client._request = fake_request  # type: ignore[method-assign]
    client._runner = runner

    await client._handle_offer(ws, _offer(client))

    types = [p["type"] for p in ws.sent]
    assert "cancel_ack" in types
    assert "assignment.final" not in types
    assert client.journal.load("a-1")["state"] == "cancelled"


async def test_handshake_rejects_non_challenge(tmp_path: Path) -> None:
    client, ws = _client(tmp_path)
    ws.frames = [{"type": "hello_ack"}]
    with pytest.raises(RuntimeError):
        await client._handshake(ws)


async def test_hello_frame_advertises_protocol_version(tmp_path: Path) -> None:
    client, ws = _client(tmp_path)
    ws.frames = [
        {"type": "challenge", "server_nonce": _b64url(secrets.token_bytes(32)),
         "expires_in": 10},
        {"type": "hello_ack", "protocol_version": PROTOCOL_VERSION,
         "min_supported_protocol_version": 1,
         "negotiated_protocol_version": PROTOCOL_VERSION},
    ]
    await client._handshake(ws)
    hello = ws.sent[0]
    assert hello["protocol_version"] == PROTOCOL_VERSION
    assert set(CLIENT_CAPABILITIES) <= set(hello["capabilities"])
    assert client.negotiated_protocol_version == PROTOCOL_VERSION


async def test_handshake_rejects_incompatible_server(tmp_path: Path) -> None:
    client, ws = _client(tmp_path)
    ws.frames = [
        {"type": "challenge", "server_nonce": _b64url(secrets.token_bytes(32)),
         "expires_in": 10},
        {"type": "hello_ack", "protocol_version": 1,
         "min_supported_protocol_version": 1},
    ]
    with pytest.raises(RuntimeError, match="protocol incompatibility"):
        await client._handshake(ws)


async def test_handshake_accepts_legacy_server_without_version(tmp_path: Path) -> None:
    client, ws = _client(tmp_path)
    ws.frames = [
        {"type": "challenge", "server_nonce": _b64url(secrets.token_bytes(32)),
         "expires_in": 10},
        {"type": "hello_ack", "heartbeat_interval": 20},
    ]
    await client._handshake(ws)
    assert client.negotiated_protocol_version == 1


async def test_goaway_sets_event_and_blocks_new_offers(tmp_path: Path) -> None:
    client, ws = _client(tmp_path)
    ws.frames = [{"type": "goaway", "reason": "rolling_deploy",
                  "reconnect_after_ms": 1500}]
    await client._receive_loop(ws)
    assert client._goaway.is_set()
    assert client._goaway_info["reason"] == "rolling_deploy"

    assert client._draining is True
    ws.frames = [{"type": "offer", "assignment_id": "a-1"}]
    await client._receive_loop(ws)
    assert client._tasks == set(), "drain 之后不能接新 offer"


async def test_drain_waits_for_in_flight_then_closes(tmp_path: Path) -> None:
    client, ws = _client(tmp_path)
    client._goaway_info = {"reconnect_after_ms": 2000, "drain_timeout_seconds": 5}
    client._goaway.set()

    async def work() -> None:
        await asyncio.sleep(0.02)

    task = asyncio.create_task(work())
    client._tasks.add(task)
    task.add_done_callback(client._tasks.discard)
    receiver = asyncio.create_task(asyncio.sleep(10))

    await client._drain_on_goaway(ws, receiver)

    assert task.done() and not task.cancelled(), "在途任务必须被等完，不能被直接砍掉"
    assert client._draining is True
    assert client._reconnect_delay == 2.0
    assert ws.closed == (4000, "goaway acknowledged")
    receiver.cancel()
    with pytest.raises(asyncio.CancelledError):
        await receiver


async def test_workspace_identity_mismatch_skips_execution(tmp_path: Path) -> None:
    """身份不符时绝不碰本地代码，但仍发 failed final 让服务端收敛。"""
    client, ws = _client(tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    client.config = replace(client.config, workspace=workspace)
    client._workspace_guard = WorkspaceGuard(workspace, client.config.device_id)
    executed: list[str] = []
    replies = {
        "claim": {"type": "claim_ack", "assignment_id": "a-1"},
        "assignment.final": {"type": "final_ack", "assignment_id": "a-1"},
    }

    async def fake_request(_ws, payload, _key):
        ws.sent.append(payload)
        return replies[payload["type"]]

    async def runner(*_args, **_kwargs):
        executed.append("run")
        return 0

    client._request = fake_request  # type: ignore[method-assign]
    client._runner = runner

    await client._handle_offer(ws, {
        "assignment_id": "a-1", "lease_epoch": 1, "prompt": "p",
        "workspace_identity_hash": "bogus",
    })

    assert executed == []
    final = next(p for p in ws.sent if p["type"] == "assignment.final")
    assert final["succeeded"] is False
    assert final["summary"]["problems"] == ["workspace_identity_mismatch"]


async def test_matching_workspace_identity_runs_execution(tmp_path: Path) -> None:
    client, ws = _client(tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    client.config = replace(client.config, workspace=workspace)
    guard = WorkspaceGuard(workspace, client.config.device_id)
    client._workspace_guard = guard
    executed: list[str] = []
    replies = {
        "claim": {"type": "claim_ack", "assignment_id": "a-1"},
        "assignment.final": {"type": "final_ack", "assignment_id": "a-1"},
    }

    async def fake_request(_ws, payload, _key):
        ws.sent.append(payload)
        return replies[payload["type"]]

    async def runner(*_args, **_kwargs):
        executed.append("run")
        return 0

    client._request = fake_request  # type: ignore[method-assign]
    client._runner = runner

    await client._handle_offer(ws, {
        "assignment_id": "a-1", "lease_epoch": 1, "prompt": "p",
        "workspace_identity_hash": guard.identity,
    })

    assert executed == ["run"]
    final = next(p for p in ws.sent if p["type"] == "assignment.final")
    assert final["succeeded"] is True


async def test_handshake_goaway_raises_with_reconnect_delay(tmp_path: Path) -> None:
    client, ws = _client(tmp_path)
    ws.frames = [
        {"type": "challenge", "server_nonce": _b64url(secrets.token_bytes(32)),
         "expires_in": 10},
        {"type": "goaway", "reason": "server_draining",
         "reconnect_after_ms": 3000},
    ]
    with pytest.raises(RuntimeError, match="draining"):
        await client._handshake(ws)
    assert client._reconnect_delay == 3.0


async def test_request_id_prevents_late_frame_crosstalk(tmp_path: Path) -> None:
    client, ws = _client(tmp_path)
    task = asyncio.create_task(client._request(
        ws, {"type": "claim", "assignment_id": "a-1", "lease_epoch": 1}, "a-1"
    ))
    await asyncio.sleep(0)
    request_id = str(ws.sent[0]["request_id"])

    late = FakeSocket([
        {"type": "final_ack", "request_id": "stale-request",
         "assignment_id": "a-1", "ok": True}
    ])
    await client._receive_loop(late)
    assert not task.done(), "不同 request_id 的迟到帧不得完成当前请求"

    current = FakeSocket([
        {"type": "claim_ack", "request_id": request_id,
         "assignment_id": "a-1", "already": False}
    ])
    await client._receive_loop(current)
    assert (await task)["type"] == "claim_ack"


async def test_final_outbox_is_replayed_on_reconnect(tmp_path: Path) -> None:
    client, ws = _client(tmp_path)
    client.journal.record_offer({"assignment_id": "a-1", "lease_epoch": 2})
    frame = {
        "type": "assignment.final",
        "assignment_id": "a-1",
        "lease_epoch": 2,
        "succeeded": True,
        "summary": None,
    }
    client.journal.enqueue_control("a-1", "final", frame)
    sent: list[dict] = []

    async def fake_request(_ws, payload, _key):
        sent.append(payload)
        return {"type": "final_ack", "assignment_id": "a-1", "ok": True}

    client._request = fake_request  # type: ignore[method-assign]
    await client._flush_outbox(ws)

    assert [p["type"] for p in sent] == ["assignment.final"]
    assert client.journal.pending_controls() == []
    assert client.journal.load("a-1")["state"] == "finished"


async def test_cancel_outbox_is_acked_and_cleared(tmp_path: Path) -> None:
    client, ws = _client(tmp_path)
    client.journal.record_offer({"assignment_id": "a-1", "lease_epoch": 2})
    frame = {
        "type": "cancel_ack",
        "assignment_id": "a-1",
        "lease_epoch": 2,
    }
    client.journal.enqueue_control("a-1", "cancel", frame)
    sent: list[dict] = []

    async def fake_request(_ws, payload, _key):
        sent.append(payload)
        return {"type": "cancel_ack", "assignment_id": "a-1", "ok": True}

    client._request = fake_request  # type: ignore[method-assign]
    await client._flush_outbox(ws)

    assert [p["type"] for p in sent] == ["cancel_ack"]
    assert client.journal.pending_controls() == []
    assert client.journal.load("a-1")["state"] == "cancelled"


async def test_final_persisted_before_delivery_on_disconnect(tmp_path: Path) -> None:
    """P1 补：执行结束即落盘终态；上传期间断线也保留 final，重连可补发。"""
    client, ws = _client(tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    client.journal = Journal(tmp_path / "journal")
    client.config = replace(client.config, workspace=workspace)

    async def runner(_args, *, event_sink=None, **_kwargs):
        (workspace / "new.py").write_text("print('x')\n", encoding="utf-8")
        event_sink({"step": 1})
        return 0

    async def fake_request(_ws, payload, _key):
        ws.sent.append(payload)
        if payload["type"] == "claim":
            return {"type": "claim_ack", "assignment_id": "a-1", "already": False}
        return {"type": "error", "code": 4408, "detail": "no response"}

    async def closed(*_args, **_kwargs):
        raise ConnectionError("connection closed during upload")

    client._runner = runner
    client._request = fake_request  # type: ignore[method-assign]
    client._upload_diff = closed  # type: ignore[method-assign]

    with pytest.raises(ConnectionError):
        await client._handle_offer(ws, _offer(client))

    # 执行已结束，但 final 必须在断线前落盘，重连才能补发、服务端不会停在 CLAIMED。
    assert client.journal.load("a-1")["state"] == "finished"
    finals = [
        frame for _aid, kind, frame in client.journal.pending_controls() if kind == "final"
    ]
    assert len(finals) == 1 and finals[0]["succeeded"] is False


async def test_session_cancellation_records_stopped_execution(tmp_path: Path) -> None:
    client, ws = _client(tmp_path)
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def runner(_args, **_kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    async def request(_ws, _payload, _key):
        return {"type": "claim_ack", "already": False}

    client._runner = runner
    client._request = request
    task = asyncio.create_task(client._handle_offer(ws, _offer(client)))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stopped.is_set()
    assert client.journal.load("a-1")["state"] == "failed"
    controls = client.journal.pending_controls()
    assert len(controls) == 1 and controls[0][1] == "final"
    assert controls[0][2]["succeeded"] is False


async def test_cancel_of_stopped_execution_closes_after_reconnect(tmp_path: Path) -> None:
    client, ws = _client(tmp_path)
    client.journal.record_offer(_offer(client))
    client.journal.mark("a-1", "failed")
    client.journal.enqueue_control("a-1", "final", {
        "type": "assignment.final", "assignment_id": "a-1", "lease_epoch": 1, "succeeded": False,
    })

    async def request(_ws, payload, _key):
        ws.sent.append(payload)
        return {"type": "cancel_ack", "ok": True}

    client._request = request
    await client._handle_cancel(ws, {"assignment_id": "a-1", "lease_epoch": 1})
    assert client.journal.load("a-1")["state"] == "cancelled"
    assert client.journal.pending_controls() == []
    assert [frame["type"] for frame in ws.sent] == ["cancel_ack"]


async def test_stale_cancel_does_not_stop_current_epoch(tmp_path: Path) -> None:
    client, ws = _client(tmp_path)
    client.journal.record_offer({**_offer(client), "lease_epoch": 2})
    client.journal.mark("a-1", "running")
    event = asyncio.Event()
    client._cancel_events["a-1"] = event
    await client._handle_cancel(ws, {"assignment_id": "a-1", "lease_epoch": 1})
    assert not event.is_set() and ws.sent == []


async def test_cancel_intent_survives_disconnect_during_diff_upload(tmp_path: Path) -> None:
    client, ws = _client(tmp_path)

    async def runner(_args, *, cancel_event=None, event_sink=None, **_kwargs):
        (tmp_path / "changed.py").write_text("value = 1\n", encoding="utf-8")
        event_sink({"step": "stopped"})
        cancel_event.set()
        return 1

    async def request(_ws, _payload, _key):
        return {"type": "claim_ack", "already": False}

    async def closed(*_args, **_kwargs):
        raise ConnectionError("disconnected during delivery")

    client._runner = runner
    client._request = request
    client._upload_diff = closed
    with pytest.raises(ConnectionError):
        await client._handle_offer(ws, _offer(client))
    controls = client.journal.pending_controls()
    assert len(controls) == 1 and controls[0][1] == "cancel"
