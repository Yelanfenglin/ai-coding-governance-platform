"""进程内设备连接注册表（D5-2）。

单副本够用；多副本必须换 Redis 路由，否则 offer 可能投递到没有该连接的进程。
注册表只反映「在线状态」，不承载任务真相——断开只影响在线，不影响 ticket/assignment。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    from fastapi import WebSocket

REPLACED_CLOSE_CODE = 4001


class DeviceRegistry:
    def __init__(self) -> None:
        self._connections: dict[str, WebSocket] = {}

    async def register(self, device_id: str, ws: WebSocket) -> None:
        """同一设备只保留最新连接；旧连接以 4001 关闭，避免双写。"""
        previous = self._connections.get(device_id)
        self._connections[device_id] = ws
        if previous is not None and previous is not ws:
            try:
                await previous.close(code=REPLACED_CLOSE_CODE, reason="replaced by newer connection")
            except Exception:  # noqa: BLE001 - 旧连接可能已断开
                pass

    def unregister(self, device_id: str, ws: WebSocket) -> None:
        if self._connections.get(device_id) is ws:
            self._connections.pop(device_id, None)

    def is_online(self, device_id: str) -> bool:
        return device_id in self._connections

    def online_devices(self) -> list[str]:
        return sorted(self._connections)

    def clear(self) -> None:
        self._connections.clear()


registry = DeviceRegistry()
