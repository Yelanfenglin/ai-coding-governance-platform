from __future__ import annotations

import secrets
import time
from uuid import uuid4

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import app.ws as ws_module
from app import pop
from app.main import app
from app.pop import b64url_encode, signing_payload
from app.protocol import (
    CLOSE_PROTOCOL,
    MIN_SUPPORTED_PROTOCOL_VERSION,
    PROTOCOL_VERSION,
    capabilities_are_compatible,
)
from app.registry import registry


class _Result:
    def __init__(self, row: object = None) -> None:
        self._row = row

    def first(self) -> object:
        return self._row

    def all(self) -> list[object]:
        return []


class _Session:
    def __init__(self, device: object = None, grant: object = None,
                 meta: object = None) -> None:
        self.device = device
        self.grant = grant
        self.meta = meta

    async def execute(self, statement: object, params: object = None) -> _Result:
        sql = str(statement)
        if "from control.devices" in sql:
            return _Result(self.device)
        if "from control.device_team_grants" in sql:
            return _Result(self.grant)
        if "from control.cluster_meta" in sql:
            return _Result(self.meta)
        return _Result()

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None


@pytest.fixture(autouse=True)
def _clean_registry():
    registry.clear()
    yield
    registry.clear()


def _keypair() -> tuple[Ed25519PrivateKey, str]:
    private = Ed25519PrivateKey.generate()
    raw = private.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    return private, b64url_encode(raw)


def _hello(private: Ed25519PrivateKey, device_id: str, server_nonce: str) -> dict:
    client_nonce = b64url_encode(secrets.token_bytes(32))
    payload = signing_payload(server_nonce, client_nonce, device_id)
    return {
        "type": "hello",
        "device_id": device_id,
        "client_nonce": client_nonce,
        "signature": b64url_encode(private.sign(payload)),
    }


def _patch_session(monkeypatch, device: object, grant: object = (1,),
                   meta: object = (7, uuid4(), False)) -> None:
    monkeypatch.setattr(ws_module, "SessionLocal", lambda: _Session(device, grant, meta))


def _expect_close(ws, code: int) -> None:
    with pytest.raises(WebSocketDisconnect) as exc:
        ws.receive_json()
    assert exc.value.code == code


def test_artifact_upload_error_frame_carries_assignment_id(monkeypatch) -> None:
    """复现项 5：失败帧缺 assignment_id 会让 daemon 的 future 挂到 30s 超时。"""
    private, public = _keypair()
    device_id = str(uuid4())
    assignment_id = str(uuid4())
    _patch_session(monkeypatch, (public, "active"), (1,), (7, uuid4(), False))

    async def fake_store(_session, **_kwargs):
        return {"ok": False, "code": 4400,
                "detail": "unsupported artifact kind for upload"}

    monkeypatch.setattr(ws_module, "store_artifact", fake_store)

    with TestClient(app) as client:
        with client.websocket_connect("/ws/devices") as ws:
            challenge = ws.receive_json()
            ws.send_json(_hello(private, device_id, challenge["server_nonce"]))
            assert ws.receive_json()["type"] == "hello_ack"
            ws.send_json({
                "type": "artifact.upload", "assignment_id": assignment_id,
                "lease_epoch": 1, "kind": "diff", "content": "x",
                "content_class": "sensitive", "sha256": "0" * 64, "size_bytes": 1,
            })
            frame = ws.receive_json()
            assert frame["type"] == "error"
            assert frame["assignment_id"] == assignment_id
            assert frame["code"] == 4400


def test_final_ack_carries_assignment_id(monkeypatch) -> None:
    """finalize_assignment 的成功返回里没有 assignment_id，必须由帧层补齐。"""
    private, public = _keypair()
    device_id = str(uuid4())
    assignment_id = str(uuid4())
    _patch_session(monkeypatch, (public, "active"), (1,), (7, uuid4(), False))

    async def fake_finalize(_session, **_kwargs):
        return {"ok": True, "ticket_id": str(uuid4()), "status": "COMPLETED",
                "ticket_sequence": 1}

    monkeypatch.setattr(ws_module, "finalize_assignment", fake_finalize)

    with TestClient(app) as client:
        with client.websocket_connect("/ws/devices") as ws:
            challenge = ws.receive_json()
            ws.send_json(_hello(private, device_id, challenge["server_nonce"]))
            assert ws.receive_json()["type"] == "hello_ack"
            ws.send_json({
                "type": "assignment.final", "assignment_id": assignment_id,
                "request_id": "req-final-1", "lease_epoch": 1, "succeeded": True,
            })
            frame = ws.receive_json()
            assert frame["type"] == "final_ack"
            assert frame["assignment_id"] == assignment_id
            assert frame["request_id"] == "req-final-1"


def test_hello_ack_carries_generation_and_capabilities(monkeypatch) -> None:
    private, public = _keypair()
    device_id = str(uuid4())
    incarnation = uuid4()
    _patch_session(monkeypatch, (public, "active"), (1,), (7, incarnation, False))

    with TestClient(app) as client:
        with client.websocket_connect("/ws/devices") as ws:
            challenge = ws.receive_json()
            assert challenge["type"] == "challenge"
            ws.send_json(_hello(private, device_id, challenge["server_nonce"]))
            ack = ws.receive_json()
            assert ack["type"] == "hello_ack"
            assert ack["device_id"] == device_id
            assert ack["deployment_generation"] == 7
            assert ack["incarnation_id"] == str(incarnation)
            assert {"heartbeat", "offer", "claim", "ack"} <= set(ack["capabilities"])
            assert registry.is_online(device_id)


def test_bad_signature_closes_4401(monkeypatch) -> None:
    _, public = _keypair()
    other_private, _ = _keypair()
    _patch_session(monkeypatch, (public, "active"))

    with TestClient(app) as client:
        with client.websocket_connect("/ws/devices") as ws:
            challenge = ws.receive_json()
            ws.send_json(_hello(other_private, str(uuid4()), challenge["server_nonce"]))
            _expect_close(ws, 4401)


def test_unknown_device_closes_4403(monkeypatch) -> None:
    private, _ = _keypair()
    _patch_session(monkeypatch, None)

    with TestClient(app) as client:
        with client.websocket_connect("/ws/devices") as ws:
            challenge = ws.receive_json()
            ws.send_json(_hello(private, str(uuid4()), challenge["server_nonce"]))
            _expect_close(ws, 4403)


def test_revoked_device_closes_4403(monkeypatch) -> None:
    private, public = _keypair()
    _patch_session(monkeypatch, (public, "revoked"))

    with TestClient(app) as client:
        with client.websocket_connect("/ws/devices") as ws:
            challenge = ws.receive_json()
            ws.send_json(_hello(private, str(uuid4()), challenge["server_nonce"]))
            _expect_close(ws, 4403)


def test_second_hello_on_same_connection_closes_4401(monkeypatch) -> None:
    private, public = _keypair()
    device_id = str(uuid4())
    _patch_session(monkeypatch, (public, "active"))

    with TestClient(app) as client:
        with client.websocket_connect("/ws/devices") as ws:
            challenge = ws.receive_json()
            ws.send_json(_hello(private, device_id, challenge["server_nonce"]))
            assert ws.receive_json()["type"] == "hello_ack"
            ws.send_json(_hello(private, device_id, challenge["server_nonce"]))
            _expect_close(ws, 4401)


def test_heartbeat_ack_and_registry_cleanup(monkeypatch) -> None:
    private, public = _keypair()
    device_id = str(uuid4())
    _patch_session(monkeypatch, (public, "active"))

    with TestClient(app) as client:
        with client.websocket_connect("/ws/devices") as ws:
            challenge = ws.receive_json()
            ws.send_json(_hello(private, device_id, challenge["server_nonce"]))
            assert ws.receive_json()["type"] == "hello_ack"
            ws.send_json({"type": "heartbeat"})
            ack = ws.receive_json()
            assert ack["type"] == "heartbeat_ack" and ack["server_time"]

    for _ in range(40):
        if not registry.online_devices():
            break
        time.sleep(0.05)
    assert registry.online_devices() == []


def test_expired_nonce_closes_4401(monkeypatch) -> None:
    private, public = _keypair()
    _patch_session(monkeypatch, (public, "active"))
    monkeypatch.setattr(pop, "NONCE_TTL_SECONDS", -1)  # 下发即过期

    with TestClient(app) as client:
        with client.websocket_connect("/ws/devices") as ws:
            challenge = ws.receive_json()
            ws.send_json(_hello(private, str(uuid4()), challenge["server_nonce"]))
            _expect_close(ws, 4401)


def test_hello_ack_advertises_protocol_and_capabilities(monkeypatch) -> None:
    private, public = _keypair()
    _patch_session(monkeypatch, (public, "active"), (1,), (7, uuid4(), False))
    with TestClient(app) as client:
        with client.websocket_connect("/ws/devices") as ws:
            challenge = ws.receive_json()
            hello = _hello(private, str(uuid4()), challenge["server_nonce"])
            hello["protocol_version"] = PROTOCOL_VERSION
            ws.send_json(hello)
            ack = ws.receive_json()
            assert ack["type"] == "hello_ack"
            assert ack["protocol_version"] == PROTOCOL_VERSION
            assert ack["min_supported_protocol_version"] == MIN_SUPPORTED_PROTOCOL_VERSION
            assert ack["negotiated_protocol_version"] == PROTOCOL_VERSION
            assert capabilities_are_compatible(ack["capabilities"])
            assert "goaway" in ack["capabilities"]


def test_n1_daemon_without_version_field_still_connects(monkeypatch) -> None:
    private, public = _keypair()
    _patch_session(monkeypatch, (public, "active"), (1,), (7, uuid4(), False))
    with TestClient(app) as client:
        with client.websocket_connect("/ws/devices") as ws:
            challenge = ws.receive_json()
            ws.send_json(_hello(private, str(uuid4()), challenge["server_nonce"]))
            ack = ws.receive_json()
            assert ack["type"] == "hello_ack"
            assert ack["negotiated_protocol_version"] == MIN_SUPPORTED_PROTOCOL_VERSION


@pytest.mark.parametrize("version", [0, PROTOCOL_VERSION + 1])
def test_unsupported_protocol_closes_4409(monkeypatch, version: int) -> None:
    private, public = _keypair()
    _patch_session(monkeypatch, (public, "active"), (1,), (7, uuid4(), False))
    with TestClient(app) as client:
        with client.websocket_connect("/ws/devices") as ws:
            challenge = ws.receive_json()
            hello = _hello(private, str(uuid4()), challenge["server_nonce"])
            hello["protocol_version"] = version
            ws.send_json(hello)
            _expect_close(ws, CLOSE_PROTOCOL)


def test_draining_server_returns_goaway_instead_of_hello_ack(monkeypatch) -> None:
    private, public = _keypair()
    _patch_session(monkeypatch, (public, "active"), (1,), (7, uuid4(), False, True))
    with TestClient(app) as client:
        with client.websocket_connect("/ws/devices") as ws:
            challenge = ws.receive_json()
            ws.send_json(_hello(private, str(uuid4()), challenge["server_nonce"]))
            frame = ws.receive_json()
            assert frame["type"] == "goaway"
            assert frame["reason"] == "server_draining"
            assert frame["deployment_generation"] == 7
            _expect_close(ws, ws_module.CLOSE_GOAWAY)
