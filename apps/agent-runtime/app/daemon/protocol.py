"""daemon 侧协议版本（A0b N-1 兼容）。

与 `apps/control-api/app/protocol.py` 的 `PROTOCOL_VERSION` 必须保持一致；
`scripts/check_protocol_sync.py` 在 CI 里钉住这一点。
"""

from __future__ import annotations

PROTOCOL_VERSION = 2
MIN_SUPPORTED_PROTOCOL_VERSION = 1

CLIENT_CAPABILITIES = (
    "heartbeat",
    "offer",
    "claim",
    "ack",
    "artifact.upload",
    "goaway",
)
