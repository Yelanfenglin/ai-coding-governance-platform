"""Production daemon entry point: `python -m app.daemon`.

Requires the same environment as `load_config()`:
- AGENT_DAEMON_WS_URL
- AGENT_DAEMON_DEVICE_ID
- AGENT_DAEMON_JOURNAL_DIR
- AGENT_DAEMON_PRIVATE_KEY or CONTROL_DEVICE_KEY_PATH / AGENT_DAEMON_KEY_PATH
- AGENT_DAEMON_WORKSPACE (defaults to current directory)

The daemon reconnects indefinitely and replays event/final/cancel outboxes.
"""

from __future__ import annotations

import asyncio

from ..cli import run_once
from .config import load_config
from .executor import offer_args
from .journal import Journal
from .ws_client import DeviceClient


async def _run() -> None:
    config = load_config()
    journal = Journal(config.journal_dir)

    client = DeviceClient(
        config,
        journal,
        runner=run_once,
        args_factory=lambda offer: offer_args(config, offer),
    )
    await client.run_forever()


def main() -> None:
    asyncio.run(_run())


if __name__ == "__main__":
    main()
