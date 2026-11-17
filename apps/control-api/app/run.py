from __future__ import annotations

import asyncio
import socket
import sys

import uvicorn

from .registry import registry


class ControlServer(uvicorn.Server):
    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        # Uvicorn 的原生 shutdown 先关闭 WS、最后才调 lifespan；排空必须提前。
        await registry.drain()
        await super().shutdown(sockets=sockets)


def _new_loop() -> asyncio.AbstractEventLoop:
    """psycopg async 不支持 Windows 默认的 ProactorEventLoop，显式用 Selector。"""
    if sys.platform == "win32":
        return asyncio.SelectorEventLoop()
    return asyncio.new_event_loop()


def main() -> None:
    from .settings import settings

    config = uvicorn.Config(
        "app.main:app",
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level.lower(),
        timeout_graceful_shutdown=5,
    )
    server = ControlServer(config)
    loop = _new_loop()
    try:
        loop.run_until_complete(server.serve())
    finally:
        loop.close()


if __name__ == "__main__":
    main()
