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
from pathlib import Path

from ..cli import run_once
from .config import load_config
from .executor import build_args
from .journal import Journal
from .ws_client import DeviceClient


async def _run() -> None:
    config = load_config()
    journal = Journal(config.journal_dir)
    state_dir = config.journal_dir / "state"

    def args_factory(offer: dict[str, object]):
        return build_args(
            prompt=str(offer.get("prompt") or ""),
            workspace=Path(str(offer.get("workspace") or config.workspace)),
            state_dir=state_dir,
            model=config.model,
            base_url=config.base_url,
            api_key=config.api_key,
        )

    client = DeviceClient(
        config,
        journal,
        runner=run_once,
        args_factory=args_factory,
    )
    await client.run_forever()


def main() -> None:
    asyncio.run(_run())


if __name__ == "__main__":
    main()
