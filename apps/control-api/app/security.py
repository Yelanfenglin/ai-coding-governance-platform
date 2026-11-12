from __future__ import annotations

import hashlib
import secrets

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError

#: OWASP 推荐的低内存 Argon2id 档位（19 MiB / t=2 / p=1）
_hasher = PasswordHasher(time_cost=2, memory_cost=19456, parallelism=1)

SESSION_COOKIE = "control_session"
CSRF_COOKIE = "control_csrf"
CSRF_HEADER = "X-CSRF-Token"


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password: str, encoded: str | None) -> bool:
    if not encoded:
        return False
    try:
        return _hasher.verify(encoded, password)
    except VerificationError:
        return False


def new_token() -> str:
    return secrets.token_urlsafe(32)


def new_csrf_token() -> str:
    return secrets.token_urlsafe(24)


def token_hash(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()
