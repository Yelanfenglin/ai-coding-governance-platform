"""WSS 协议版本协商（A0b N-1 兼容）。

规则：服务端升到 N 时必须继续接受 N-1 客户端；不带 `protocol_version` 的 hello
按 N-1 处理（老 daemon），带非法值或过新/过老版本一律 4409 拒绝。

`BASELINE_CAPABILITIES` 是 N-1 客户端依赖的最小能力集合，`CAPABILITIES` 只能
新增不能删——CI 用回归测试钉住这条，避免升级时悄悄破坏老客户端。
"""

from __future__ import annotations

PROTOCOL_VERSION = 2
MIN_SUPPORTED_PROTOCOL_VERSION = 1
CLOSE_PROTOCOL = 4409

#: v1 客户端依赖的能力；删掉任何一个都会让 N-1 客户端握手后无法工作。
BASELINE_CAPABILITIES = frozenset({"heartbeat", "offer", "claim", "ack"})
#: v2 新增 goaway（优雅停机）与协议协商本身。
CAPABILITIES = tuple(sorted(BASELINE_CAPABILITIES | {"goaway", "protocol_negotiation"}))


def negotiate(client_version: object) -> tuple[int, str | None]:
    """返回 (协商后的版本, 拒绝原因)。

    `None` 表示老客户端没带字段，按 `MIN_SUPPORTED_PROTOCOL_VERSION` 兼容；
    非数字的显式值是协议错误，不回退。
    """
    if client_version is None:
        return MIN_SUPPORTED_PROTOCOL_VERSION, None
    try:
        version = int(client_version)
    except (TypeError, ValueError):
        return 0, "malformed protocol_version"
    if version < MIN_SUPPORTED_PROTOCOL_VERSION:
        return version, "protocol version too old"
    if version > PROTOCOL_VERSION:
        return version, "protocol version newer than server"
    return version, None


def capabilities_are_compatible(capabilities: object) -> bool:
    """检查服务端下发的 capabilities 是否仍是 N-1 基线的超集。"""
    if not isinstance(capabilities, (list, tuple, set, frozenset)):
        return False
    return BASELINE_CAPABILITIES <= set(capabilities)
