"""Shared helpers for control-api E2E scripts.

After session-backed state-changing endpoints enforce CSRF, every script that
logs in and then POSTs/PUTs/DELETEs must echo the `control_csrf` cookie into
`X-CSRF-Token`. Keep this logic in one place so a future header/cookie rename
does not silently break the verification suite.
"""

from __future__ import annotations

import subprocess
from http.cookies import SimpleCookie
from typing import Any

CSRF_COOKIE = "control_csrf"
CSRF_HEADER = "X-CSRF-Token"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def csrf_from_cookie(cookie: str | None) -> str | None:
    """Extract the CSRF token from an explicit Cookie header."""
    if not cookie:
        return None
    jar = SimpleCookie()
    jar.load(cookie)
    morsel = jar.get(CSRF_COOKIE)
    return morsel.value if morsel else None


def csrf_from_opener(opener: Any) -> str | None:
    """Extract the CSRF token from a urllib opener's cookie jar."""
    for handler in getattr(opener, "handlers", ()):  # type: ignore[attr-defined]
        jar = getattr(handler, "cookiejar", None)
        if jar is None:
            continue
        for item in jar:
            if item.name == CSRF_COOKIE:
                return str(item.value)
    return None


def apply_csrf(
    headers: dict[str, str],
    method: str,
    *,
    cookie: str | None = None,
    csrf: str | None = None,
    opener: Any = None,
) -> dict[str, str]:
    """Attach the CSRF header for unsafe methods when a token is available."""
    if method.upper() in SAFE_METHODS:
        return headers
    token = csrf or csrf_from_cookie(cookie) or csrf_from_opener(opener)
    if token:
        headers[CSRF_HEADER] = token
    return headers


def encrypted_prompt_fixture(
    prompt: str = "D5 fixture prompt",
    api_container: str = "embedded-ai-coding-control-api-1",
) -> tuple[str, str, int]:
    """Ask the running control-api to encrypt a fixture prompt with its own key.

    Old D5 scripts inserted `decode('00','hex')`; pending_offers now correctly
    refuses to send offers whose ciphertext cannot be authenticated.
    """
    code = (
        "from app.crypto import encrypt_prompt; import sys; "
        "ct, nonce, version = encrypt_prompt(sys.argv[1]); "
        "print(ct.hex(), nonce.hex(), version)"
    )
    result = subprocess.run(
        ["docker", "exec", "-i", api_container, "python", "-c", code, prompt],
        capture_output=True, text=True, timeout=60, check=True,
    )
    ciphertext_hex, nonce_hex, version = result.stdout.strip().splitlines()[-1].split()
    return ciphertext_hex, nonce_hex, int(version)
