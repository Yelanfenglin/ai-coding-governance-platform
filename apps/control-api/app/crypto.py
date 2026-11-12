from __future__ import annotations

import base64
import hashlib
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .settings import settings

NONCE_SIZE = 12


class PromptCipherError(RuntimeError):
    """Prompt 加解密失败；调用方必须 fail-closed（不得回退明文）。"""


def _key() -> bytes:
    raw = settings.prompt_key
    if not raw:
        raise PromptCipherError("CONTROL_PROMPT_KEY is not configured")
    try:
        # validate=True：urlsafe_b64decode 默认会静默丢弃非法字符，可能解出
        # 「长度刚好 32 但内容不对」的密钥，必须显式拒绝。
        key = base64.b64decode(
            raw + "=" * (-len(raw) % 4), altchars=b"-_", validate=True
        )
    except Exception as exc:  # noqa: BLE001 - 配置错误统一转为 fail-closed
        raise PromptCipherError("CONTROL_PROMPT_KEY is not valid base64url") from exc
    if len(key) != 32:
        raise PromptCipherError("CONTROL_PROMPT_KEY must decode to 32 bytes")
    return key


def prompt_hash(plaintext: str) -> str:
    return hashlib.sha256(plaintext.encode("utf-8")).hexdigest()


def encrypt_prompt(plaintext: str) -> tuple[bytes, bytes, int]:
    """返回 (ciphertext, nonce, key_version)，对应 tickets.prompt_* 三列。"""
    nonce = os.urandom(NONCE_SIZE)
    ciphertext = AESGCM(_key()).encrypt(nonce, plaintext.encode("utf-8"), None)
    return ciphertext, nonce, settings.prompt_key_version


def decrypt_prompt(ciphertext: bytes, nonce: bytes, key_version: int) -> str:
    if key_version != settings.prompt_key_version:
        raise PromptCipherError(f"unsupported prompt key version: {key_version}")
    key = _key()  # 缺密钥在这里直接 fail-closed，保留明确原因
    try:
        return AESGCM(key).decrypt(nonce, ciphertext, None).decode("utf-8")
    except Exception as exc:  # noqa: BLE001 - 任何解密失败都必须 fail-closed
        reason = (
            "prompt ciphertext failed authentication"
            if isinstance(exc, InvalidTag)
            else "prompt decryption failed"
        )
        raise PromptCipherError(reason) from exc
