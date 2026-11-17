"""真实 Redis 路由集成测试；CONTROL_TEST_REDIS_URL 必须指向独立测试实例。"""

from __future__ import annotations

import asyncio
import os
from uuid import uuid4

import pytest

from app import device_routing
from app.registry import DeviceRegistry


class Socket:
    def __init__(self, *, blocked: bool = False, broken: bool = False) -> None:
        self.sent: list[dict] = []
        self.closed = asyncio.Event()
        self.writing = asyncio.Event()
        self.release = asyncio.Event()
        self.broken = broken
        if not blocked:
            self.release.set()

    async def send_json(self, payload):
        self.writing.set()
        await self.release.wait()
        if self.broken:
            raise RuntimeError("socket closed")
        self.sent.append(payload)

    async def close(self, **_kwargs):
        self.closed.set()


@pytest.fixture
async def peers():
    url = os.environ.get("CONTROL_TEST_REDIS_URL")
    if not url:
        pytest.skip("set CONTROL_TEST_REDIS_URL to run real Redis routing tests")
    namespace = f"test-control-routing:{uuid4().hex}"
    a, b = DeviceRegistry(), DeviceRegistry()
    await a.start(url, namespace)
    await b.start(url, namespace)
    try:
        yield a, b
    finally:
        for peer in (a, b):
            await peer.close_all(1000, "test finished")
            await peer.stop()


async def test_remote_delivery_waits_for_socket_write(peers):
    a, b = peers
    ws = Socket(blocked=True)
    await a.register("device", ws)
    sending = asyncio.create_task(b.send("device", {"type": "offer"}))
    await asyncio.wait_for(ws.writing.wait(), timeout=2)
    assert not sending.done()
    ws.release.set()
    assert await sending is True
    assert ws.sent == [{"type": "offer"}]


async def test_failed_socket_is_not_reported_as_delivered(peers):
    a, b = peers
    ws = Socket(broken=True)
    await a.register("device", ws)
    assert await b.send("device", {"type": "offer"}) is False


async def test_offline_or_expired_owner_is_not_delivered(peers):
    a, b = peers
    assert await b.send("offline", {"type": "offer"}) is False
    ws = Socket()
    await a.register("device", ws)
    await a._routing.redis.delete(a._routing._key("device"))
    assert not await a.renew("device", ws)
    assert await b.send("device", {"type": "offer"}) is False
    assert not ws.sent


async def test_replacement_and_old_cleanup_preserve_new_owner(peers):
    a, b = peers
    old, new = Socket(), Socket()
    await a.register("device", old)
    await b.register("device", new)
    await asyncio.wait_for(old.closed.wait(), timeout=2)
    await a.unregister("device", old)
    assert await b.renew("device", new)
    assert not await a.send("device", {"type": "claim_ack"}, websocket=old)
    assert await a.send("device", {"type": "offer"})
    assert new.sent == [{"type": "offer"}]


async def test_old_local_connection_cannot_unregister_new_connection(peers):
    a, b = peers
    old, new = Socket(), Socket()
    await a.register("device", old)
    await a.register("device", new)
    await a.unregister("device", old)
    assert await b.send("device", {"type": "cancel.request"})
    assert new.sent == [{"type": "cancel.request"}]


async def test_shutdown_broadcast_is_local_and_admin_broadcast_is_global(peers):
    a, b = peers
    first, second = Socket(), Socket()
    await a.register("first", first)
    await b.register("second", second)
    assert await a.broadcast({"type": "local"}) == 1
    assert not second.sent
    assert await a.broadcast({"type": "global"}, cluster=True) == 2
    assert first.sent == [{"type": "local"}, {"type": "global"}]
    assert second.sent == [{"type": "global"}]


async def test_subscriber_without_write_ack_is_not_delivery(peers, monkeypatch):
    a, b = peers
    monkeypatch.setattr(device_routing, "SEND_TIMEOUT_SECONDS", 0.1)
    channel = a._routing._channel("unresponsive")
    async with a._routing.redis.pubsub() as subscriber:
        await subscriber.subscribe(channel)
        await subscriber.get_message(timeout=1)
        await a._routing.redis.set(a._routing._key("device"), "unresponsive:connection", ex=10)
        try:
            assert await b.send("device", {"type": "offer"}) is False
            assert not b._routing.pending
        finally:
            await a._routing.redis.delete(a._routing._key("device"))


async def test_subscription_failure_closes_sockets_and_recovers(peers):
    a, b = peers
    ws = Socket()
    await a.register("device", ws)
    clients = await a._routing.redis.client_list(_type="pubsub")
    client = next(row for row in clients if row["name"] == f"device-router-{a._routing.instance}")
    await b._routing.redis.client_kill_filter(_id=client["id"])
    await asyncio.wait_for(ws.closed.wait(), timeout=5)
    async with asyncio.timeout(5):
        while not await a.routing_ready():
            await asyncio.sleep(0.05)
    replacement = Socket()
    await a.register("device", replacement)
    assert await b.send("device", {"type": "offer"})
    assert replacement.sent == [{"type": "offer"}]
