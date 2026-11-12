"""进程内设备连接注册表（D5-2 / D6）。

单副本够用；多副本必须换 Redis 路由，否则推送可能落到没有该连接的进程。
注册表只反映「在线状态」，不承载任务真相——断开只影响在线，不影响 ticket/assignment。

每个连接配一把 asyncio.Lock：HTTP 路由（dispatch/cancel）与 WSS 收帧循环会并发写同一
WebSocket，不加锁会出现帧交错。
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover
    from fastapi import WebSocket

REPLACED_CLOSE_CODE = 4001


class DeviceRegistry:
    def __init__(self) -> None:
        self._connections: dict[str, tuple[WebSocket, asyncio.Lock]] = {}

    async def register(self, device_id: str, ws: WebSocket) -> None:
        """同一设备只保留最新连接；旧连接以 4001 关闭，避免双写。"""
        previous = self._connections.get(device_id)
        self._connections[device_id] = (ws, asyncio.Lock())
        if previous is not None and previous[0] is not ws:
            try:
                await previous[0].close(
                    code=REPLACED_CLOSE_CODE, reason="replaced by newer connection"
                )
            except Exception:  # noqa: BLE001 - 旧连接可能已断开
                pass

    def unregister(self, device_id: str, ws: WebSocket) -> None:
        entry = self._connections.get(device_id)
        if entry is not None and entry[0] is ws:
            self._connections.pop(device_id, None)

    async def send(self, device_id: str, payload: dict[str, Any]) -> bool:
        """向在线设备投递一帧；离线返回 False，调用方靠重连补偿兜底。"""
        entry = self._connections.get(device_id)
        if entry is None:
            return False
        ws, lock = entry
        async with lock:
            await ws.send_json(payload)
        return True

    def is_online(self, device_id: str) -> bool:
        return device_id in self._connections

    def online_devices(self) -> list[str]:
        return sorted(self._connections)

    def clear(self) -> None:
        self._connections.clear()


registry = DeviceRegistry()
