"""进程内设备连接注册表（D5-2 / D6）。

单副本默认使用本地连接；配置 Redis 后按连接 token 跨实例转发。
注册表只反映「在线状态」，不承载任务真相——断开只影响在线，不影响 ticket/assignment。

每个连接配一把 asyncio.Lock：HTTP 路由（dispatch/cancel）与 WSS 收帧循环会并发写同一
WebSocket，不加锁会出现帧交错。
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover
    from fastapi import WebSocket

    from .device_routing import RedisDeviceRouter

REPLACED_CLOSE_CODE = 4001
# 生命周期日志使用 app.run 已配置的服务器日志器，确保 INFO 排空记录可见。
logger = logging.getLogger("uvicorn.error")


class DeviceRegistry:
    def __init__(self) -> None:
        self._connections: dict[str, tuple[WebSocket, asyncio.Lock]] = {}
        self._routing: RedisDeviceRouter | None = None
        self.draining = False

    async def start(self, redis_url: str, namespace: str) -> None:
        self.draining = False
        if redis_url:
            from .device_routing import RedisDeviceRouter

            router = RedisDeviceRouter(self, redis_url, namespace)
            await router.start()
            self._routing = router

    async def stop(self) -> None:
        if self._routing is not None:
            await self._routing.aclose()
            self._routing = None

    async def routing_ready(self) -> bool:
        return self._routing is None or await self._routing.healthy()

    async def register(self, device_id: str, ws: WebSocket) -> None:
        if self._routing is not None:
            await self._routing.register(device_id, ws)
        else:
            await self._register_local(device_id, ws)

    async def _register_local(self, device_id: str, ws: WebSocket) -> None:
        """同一设备只保留最新连接；旧连接以 4001 关闭，避免双写。"""
        if self.draining:
            raise ConnectionError("server draining")
        previous = self._connections.get(device_id)
        self._connections[device_id] = (ws, asyncio.Lock())
        if previous is not None and previous[0] is not ws:
            try:
                await previous[0].close(
                    code=REPLACED_CLOSE_CODE, reason="replaced by newer connection"
                )
            except Exception:  # noqa: BLE001 - 旧连接可能已断开
                pass

    async def unregister(self, device_id: str, ws: WebSocket) -> None:
        if self._routing is not None:
            await self._routing.unregister(device_id, ws)
        else:
            self._unregister_local(device_id, ws)

    def _unregister_local(self, device_id: str, ws: WebSocket) -> None:
        entry = self._connections.get(device_id)
        if entry is not None and entry[0] is ws:
            self._connections.pop(device_id, None)

    async def renew(self, device_id: str, ws: WebSocket) -> bool:
        if self._routing is not None:
            return await self._routing.renew(device_id, ws)
        return self._connections.get(device_id, (None,))[0] is ws

    async def send(self, device_id: str, payload: dict[str, Any], *, websocket: WebSocket | None = None) -> bool:
        if self._routing is not None:
            return await self._routing.send(device_id, payload, websocket=websocket)
        return await self._send_local(device_id, payload, websocket=websocket)

    async def _send_local(self, device_id: str, payload: dict[str, Any], *,
                          websocket: WebSocket | None = None) -> bool:
        """向在线设备投递一帧；离线返回 False，调用方靠重连补偿兜底。"""
        entry = self._connections.get(device_id)
        if entry is None:
            return False
        ws, lock = entry
        async with lock:
            if self.draining and payload.get("type") == "offer":
                return False
            if self._connections.get(device_id) is not entry or (websocket is not None and ws is not websocket):
                return False
            await ws.send_json(payload)
        return True

    async def broadcast(self, payload: dict[str, Any], *, cluster: bool = False) -> int:
        """向所有在线设备广播一帧（goaway 用）；返回成功投递数。

        单个连接失败不影响其它连接：drain 必须尽量通知到每一台设备。
        """
        if cluster and self._routing is not None:
            return await self._routing.broadcast(payload)
        delivered = 0
        for device_id in list(self._connections):
            try:
                if await self._send_local(device_id, payload):
                    delivered += 1
            except Exception:  # noqa: BLE001 - 已断开的连接直接跳过
                pass
        return delivered

    async def wait_until_empty(self, timeout: float) -> bool:
        """等待 daemon 收到 goaway 后主动关连接；超时后再由服务端强制关闭。"""
        deadline = time.monotonic() + max(0.0, timeout)
        while self._connections and time.monotonic() < deadline:
            await asyncio.sleep(0.1)
        return not self._connections

    async def drain(self, timeout: float = 30.0) -> None:
        """在 ASGI 服务器关闭 WS 前排空本实例；不改库内全局派工闸门。"""
        if self.draining:
            return
        self.draining = True
        logger.info("device drain started: connections=%s budget=%s", len(self._connections), timeout)
        try:
            async with asyncio.timeout(timeout):
                await self.broadcast(
                    {"type": "goaway", "reason": "server_shutdown", "reconnect_after_ms": 1000,
                     "drain_timeout_seconds": timeout}
                )
                await self.wait_until_empty(timeout)
        except TimeoutError:
            logger.warning("device drain deadline reached; closing remaining connections")
        try:
            async with asyncio.timeout(2):
                await self.close_all(code=4000, reason="server shutting down")
        except TimeoutError:
            # 随后的 Uvicorn shutdown 还会关闭底层连接；Redis 归属由 token/TTL 保护。
            logger.warning("device connection cleanup exceeded shutdown reserve")
        logger.info("device drain finished")

    async def close_all(self, code: int, reason: str) -> int:
        """带连接锁关闭全部连接；先摘表再关，避免与并发 send 交错。"""
        entries = list(self._connections.items())
        self._connections.clear()
        closed = 0
        for _device_id, (ws, lock) in entries:
            await self.unregister(_device_id, ws)
            async with lock:
                try:
                    await ws.close(code=code, reason=reason)
                    closed += 1
                except Exception:  # noqa: BLE001 - 连接可能已断开
                    pass
        return closed

    def is_online(self, device_id: str) -> bool:
        return device_id in self._connections

    def online_devices(self) -> list[str]:
        return sorted(self._connections)

    def clear(self) -> None:
        self._connections.clear()
        self.draining = False


registry = DeviceRegistry()
