from __future__ import annotations

import asyncio
import sys


def _new_loop() -> asyncio.AbstractEventLoop:
    """psycopg async 不支持 Windows 默认的 ProactorEventLoop，显式用 Selector。"""
    if sys.platform == "win32":
        return asyncio.SelectorEventLoop()
    return asyncio.new_event_loop()


def main() -> None:
    import uvicorn

    from .settings import settings

    config = uvicorn.Config(
        "app.main:app",
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level.lower(),
    )
    server = uvicorn.Server(config)
    loop = _new_loop()
    try:
        loop.run_until_complete(server.serve())
    finally:
        loop.close()


if __name__ == "__main__":
    main()
