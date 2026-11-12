"""设备 Proof-of-Possession：challenge nonce 与 Ed25519 验签（§D5-2）。

签名载荷固定为 80 字节二进制：
    server_nonce(32B) || client_nonce(32B) || device_id(UUID 16B)

**不能按字符串直接拼接**：那样 ("ab","c","d") 与 ("a","bc","d") 字节串相同，
而 client_nonce 由客户端控制，会引入边界歧义。

nonce 只存进程内（单副本 OK）；多副本必须换 Redis 路由，否则 challenge 和 hello
可能落在不同副本上。`issue_server_nonce` 用 monotonic 计时，重启即失效。
"""

from __future__ import annotations

import base64
import secrets
import time
from uuid import UUID

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

NONCE_BYTES = 32
NONCE_TTL_SECONDS = 10
CONNECT_TIMEOUT_SECONDS = 30

_nonces: dict[str, float] = {}


def b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def b64url_decode(text: str) -> bytes:
    if not isinstance(text, str) or not text:
        raise ValueError("empty base64url value")
    return base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_", validate=True)


def _purge(now: float) -> None:
    for key in [k for k, exp in _nonces.items() if exp < now]:
        _nonces.pop(key, None)


def issue_server_nonce() -> str:
    now = time.monotonic()
    _purge(now)
    nonce = b64url_encode(secrets.token_bytes(NONCE_BYTES))
    _nonces[nonce] = now + NONCE_TTL_SECONDS
    return nonce


def consume_server_nonce(nonce: str) -> bool:
    """一次性消费：无论成功失败都从表里删除，防止重放。"""
    now = time.monotonic()
    _purge(now)
    expires_at = _nonces.pop(nonce, None)
    return expires_at is not None and expires_at >= now


def signing_payload(server_nonce: str, client_nonce: str, device_id: UUID | str) -> bytes:
    server = b64url_decode(server_nonce)
    client = b64url_decode(client_nonce)
    if len(server) != NONCE_BYTES or len(client) != NONCE_BYTES:
        raise ValueError("nonce must decode to 32 bytes")
    return server + client + UUID(str(device_id)).bytes


def verify_signature(public_key: str, payload: bytes, signature: str) -> bool:
    try:
        key = Ed25519PublicKey.from_public_bytes(b64url_decode(public_key))
        key.verify(b64url_decode(signature), payload)
        return True
    except (InvalidSignature, ValueError):
        return False
