"""A0b drain：门禁、registry 广播/关闭、goaway 帧与握手期拒绝。"""

from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest

from app.dispatch_gate import evaluate_dispatch_gate
from app.registry import registry
from app.routes.admin import DrainRequest, goaway_frame


class _Result:
    def __init__(self, row: object = None) -> None:
        self._row = row

    def first(self) -> object:
        return self._row

    def all(self) -> list[object]:
        return []


class _Session:
    def __init__(self, row: object) -> None:
        self.row = row
        self.calls: list[tuple[str, object]] = []

    async def execute(self, statement: object, params: object = None) -> _Result:
        self.calls.append((str(statement), params))
        return _Result(self.row)


class FakeWS:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.closed: tuple[int, str] | None = None

    async def send_json(self, payload: dict) -> None:
        self.sent.append(payload)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = (code, reason)


@pytest.fixture(autouse=True)
def _clean_registry():
    registry.clear()
    yield
    registry.clear()


def test_dispatch_gate_blocks_when_draining() -> None:
    session = _Session((True, uuid4(), True))
    gate = asyncio.run(evaluate_dispatch_gate(session))
    assert gate.allowed is False and gate.reason == "draining"
    assert "draining" in session.calls[0][0]


def test_dispatch_gate_legacy_two_column_stub_still_works() -> None:
    session = _Session((False, uuid4()))
    gate = asyncio.run(evaluate_dispatch_gate(session))
    assert gate.allowed is False and gate.reason == "dispatch_disabled"


def test_goaway_frame_carries_reconnect_and_generation() -> None:
    frame = goaway_frame(DrainRequest(reason="rolling_deploy",
                                      reconnect_after_ms=2500,
                                      drain_timeout_seconds=45), 7)
    assert frame == {
        "type": "goaway", "reason": "rolling_deploy",
        "reconnect_after_ms": 2500, "drain_timeout_seconds": 45,
        "deployment_generation": 7,
    }


def test_broadcast_reaches_all_online_devices() -> None:
    sockets = [FakeWS(), FakeWS()]
    asyncio.run(registry.register("d-1", sockets[0]))  # type: ignore[arg-type]
    asyncio.run(registry.register("d-2", sockets[1]))  # type: ignore[arg-type]

    delivered = asyncio.run(registry.broadcast({"type": "goaway", "reason": "drain"}))

    assert delivered == 2
    assert all(ws.sent == [{"type": "goaway", "reason": "drain"}] for ws in sockets)


def test_broadcast_survives_one_broken_connection() -> None:
    class Broken(FakeWS):
        async def send_json(self, payload: dict) -> None:
            raise RuntimeError("connection gone")

    good = FakeWS()
    asyncio.run(registry.register("d-1", Broken()))  # type: ignore[arg-type]
    asyncio.run(registry.register("d-2", good))  # type: ignore[arg-type]

    assert asyncio.run(registry.broadcast({"type": "goaway"})) == 1
    assert len(good.sent) == 1


def test_close_all_uses_lock_and_clears_registry() -> None:
    sockets = [FakeWS(), FakeWS()]
    asyncio.run(registry.register("d-1", sockets[0]))  # type: ignore[arg-type]
    asyncio.run(registry.register("d-2", sockets[1]))  # type: ignore[arg-type]

    closed = asyncio.run(registry.close_all(code=4000, reason="shutdown"))

    assert closed == 2
    assert registry.online_devices() == []
    assert all(ws.closed == (4000, "shutdown") for ws in sockets)


async def test_local_shutdown_waits_for_delivery_and_blocks_only_new_offers() -> None:
    from app.registry import DeviceRegistry

    local, other = DeviceRegistry(), DeviceRegistry()
    active, peer = FakeWS(), FakeWS()
    await local.register("active", active)
    await other.register("peer", peer)
    draining = asyncio.create_task(local.drain(timeout=1))
    while not active.sent:
        await asyncio.sleep(0)
    assert not draining.done()
    assert active.sent[0]["type"] == "goaway"
    assert not await local.send("active", {"type": "offer"})
    assert await local.send("active", {"type": "final_ack"})
    assert await other.send("peer", {"type": "offer"})
    with pytest.raises(ConnectionError, match="draining"):
        await local.register("new", FakeWS())
    await local.unregister("active", active)
    await draining
    await local.drain(timeout=1)
    assert sum(frame["type"] == "goaway" for frame in active.sent) == 1


async def test_local_shutdown_deadline_closes_unresponsive_device() -> None:
    from app.registry import DeviceRegistry

    local, ws = DeviceRegistry(), FakeWS()
    await local.register("active", ws)
    await asyncio.wait_for(local.drain(timeout=0.01), timeout=0.5)
    assert ws.closed == (4000, "server shutting down")
    assert not local.online_devices()


async def test_server_drains_before_native_websocket_shutdown(monkeypatch) -> None:
    import uvicorn

    from app import run

    order = []

    async def drain():
        order.append("device_goaway_and_delivery")

    async def native_shutdown(_server, sockets=None):
        order.append("native_connection_close")

    monkeypatch.setattr(run.registry, "drain", drain)
    monkeypatch.setattr(uvicorn.Server, "shutdown", native_shutdown)
    await run.ControlServer(uvicorn.Config("app.main:app")).shutdown()
    assert order == ["device_goaway_and_delivery", "native_connection_close"]
