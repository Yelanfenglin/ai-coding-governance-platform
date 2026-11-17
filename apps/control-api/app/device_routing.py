"""Redis 只承载连接归属与即时转发；任务/命令仍以 PostgreSQL 为准。"""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import suppress
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from fastapi import WebSocketDisconnect
from redis.asyncio import Redis
from redis.exceptions import RedisError

if TYPE_CHECKING:
    from fastapi import WebSocket

    from .registry import DeviceRegistry

logger = logging.getLogger(__name__)
LEASE_SECONDS = 90
SEND_TIMEOUT_SECONDS = 3.0
_RELEASE = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('del', KEYS[1])
end
return 0
"""
_RENEW = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('expire', KEYS[1], ARGV[2])
end
return 0
"""


class RedisDeviceRouter:
    def __init__(self, local: DeviceRegistry, url: str, namespace: str) -> None:
        self.local = local
        self.instance = uuid4().hex
        self.redis = Redis.from_url(url, decode_responses=True, socket_connect_timeout=2,
                                    socket_timeout=5, health_check_interval=10,
                                    client_name=f"device-router-{self.instance}")
        self.prefix = namespace.rstrip(":")
        self.channel = self._channel(self.instance)
        self.bindings: dict[str, tuple[str, WebSocket]] = {}
        self.pending: dict[str, asyncio.Future[bool]] = {}
        self.ready = False
        self._subscribed = asyncio.Event()
        self._registrations = asyncio.Lock()
        self._listener: asyncio.Task | None = None

    def _channel(self, instance: str) -> str:
        return f"{self.prefix}:instance:{instance}"

    def _key(self, device: str) -> str:
        return f"{self.prefix}:device:{device}"

    async def start(self) -> None:
        self._listener = asyncio.create_task(self._listen())
        try:
            await asyncio.wait_for(self._subscribed.wait(), timeout=5)
        except BaseException:
            await self.aclose()
            raise

    async def aclose(self) -> None:
        self.ready = False
        if self._listener is not None:
            self._listener.cancel()
            with suppress(asyncio.CancelledError):
                await self._listener
            self._listener = None
        self._fail_pending()
        await self.redis.aclose()

    def _fail_pending(self) -> None:
        for future in self.pending.values():
            if not future.done():
                future.set_result(False)

    async def healthy(self) -> bool:
        try:
            return (self.ready and self._listener is not None and not self._listener.done()
                    and bool(await self.redis.ping()))
        except RedisError:
            return False

    async def register(self, device: str, ws: WebSocket) -> None:
        if not self.ready:
            raise ConnectionError("device routing unavailable")
        async with self._registrations:
            token = f"{self.instance}:{uuid4().hex}"
            await self.local._register_local(device, ws)
            self.bindings[device] = (token, ws)
            try:
                previous = await self.redis.set(self._key(device), token, ex=LEASE_SECONDS, get=True)
                if previous and previous != token:
                    instance = previous.split(":", 1)[0]
                    await self.redis.publish(self._channel(instance), json.dumps(
                        {"op": "replace", "device": device, "token": previous}))
                if await self.redis.get(self._key(device)) != token:
                    raise ConnectionError("device connection replaced")
            except (RedisError, ConnectionError):
                await self.unregister(device, ws)
                await ws.close(code=1013, reason="device routing unavailable or replaced")
                raise

    async def unregister(self, device: str, ws: WebSocket) -> None:
        binding = self.bindings.get(device)
        self.local._unregister_local(device, ws)
        if binding is None or binding[1] is not ws:
            return
        self.bindings.pop(device, None)
        # 必须比较完整连接 token；旧连接 finally 不能删掉新连接的归属。
        with suppress(RedisError):
            await self.redis.eval(_RELEASE, 1, self._key(device), binding[0])

    async def renew(self, device: str, ws: WebSocket) -> bool:
        binding = self.bindings.get(device)
        if not self.ready or binding is None or binding[1] is not ws:
            return False
        return bool(await self.redis.eval(_RENEW, 1, self._key(device), binding[0], LEASE_SECONDS))

    async def send(self, device: str, payload: dict[str, Any], *, websocket: WebSocket | None = None) -> bool:
        try:
            if not self.ready:
                return False
            token = await self.redis.get(self._key(device))
            binding = self.bindings.get(device)
            if binding and binding[0] == token:
                return await self.local._send_local(device, payload, websocket=websocket or binding[1])
            # WS 的应答只能回该连接，不能被旧连接转发到另一台机器的新连接。
            if websocket is not None or not token:
                return False
            request = uuid4().hex
            future = asyncio.get_running_loop().create_future()
            self.pending[request] = future
            try:
                subscribed = await self.redis.publish(self._channel(token.split(":", 1)[0]), json.dumps(
                    {"op": "send", "device": device, "token": token, "payload": payload,
                     "request": request, "reply": self.channel}))
                if not subscribed:
                    return False
                return await asyncio.wait_for(future, timeout=SEND_TIMEOUT_SECONDS)
            finally:
                self.pending.pop(request, None)
        except (RedisError, TimeoutError, RuntimeError, WebSocketDisconnect, OSError):
            # offer/cancel 已落 PG；失败不能冒充送达，设备重连后沿用既有补发。
            return False

    async def broadcast(self, payload: dict[str, Any]) -> int:
        delivered = 0
        prefix = f"{self.prefix}:device:"
        async for key in self.redis.scan_iter(match=prefix + "*"):
            delivered += int(await self.send(key[len(prefix):], payload))
        return delivered

    async def _handle(self, message: dict[str, Any]) -> None:
        op = message.get("op")
        if op == "ack":
            future = self.pending.get(message.get("request"))
            if future is not None and not future.done():
                future.set_result(message.get("delivered") is True)
            return
        device, token = message.get("device"), message.get("token")
        binding = self.bindings.get(device)
        owns = binding is not None and binding[0] == token
        if op == "replace":
            if owns:
                await self.unregister(device, binding[1])
                with suppress(RuntimeError, WebSocketDisconnect, OSError):
                    await binding[1].close(code=4001, reason="replaced by newer connection")
            return
        if op != "send":
            return
        delivered = False
        if owns and await self.redis.get(self._key(device)) == token:
            try:
                delivered = await asyncio.wait_for(self.local._send_local(
                    device, message["payload"], websocket=binding[1]), timeout=SEND_TIMEOUT_SECONDS)
            except (RuntimeError, TimeoutError, WebSocketDisconnect, OSError):
                logger.warning("device socket write failed during routed delivery")
        await self.redis.publish(message["reply"], json.dumps(
            {"op": "ack", "request": message["request"], "delivered": delivered}))

    async def _listen(self) -> None:
        while True:
            try:
                async with self.redis.pubsub() as pubsub:
                    await pubsub.subscribe(self.channel)
                    while True:
                        message = await pubsub.get_message(ignore_subscribe_messages=False, timeout=1)
                        if message is None:
                            continue
                        if message["type"] == "subscribe":
                            self.ready = True
                            self._subscribed.set()
                        elif message["type"] == "message":
                            try:
                                await self._handle(json.loads(message["data"]))
                            except (ValueError, KeyError, TypeError):
                                logger.warning("invalid device routing message")
            except RedisError:
                self.ready = False
                self._fail_pending()
                # Pub/Sub 不保留断线期间的消息；关闭本地 WS 触发 PG 命令重放。
                await self.local.close_all(code=1013, reason="device routing reconnecting")
                logger.warning("device routing disconnected; retrying subscription")
                await asyncio.sleep(1)
