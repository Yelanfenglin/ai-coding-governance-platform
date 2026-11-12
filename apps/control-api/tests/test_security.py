from __future__ import annotations

import pytest
from fastapi import HTTPException

from app import security
from app.deps import AuthContext, require_csrf


def test_password_roundtrip_and_reject():
    encoded = security.hash_password("correct horse battery staple")
    assert encoded.startswith("$argon2")
    assert security.verify_password("correct horse battery staple", encoded)
    assert not security.verify_password("wrong", encoded)
    assert not security.verify_password("x", None)


def test_token_helpers_are_stable_and_unique():
    raw = security.new_token()
    assert raw != security.new_token()
    assert security.token_hash(raw) == security.token_hash(raw)
    assert len(security.token_hash(raw)) == 64


def test_csrf_requires_header_cookie_match():
    auth = AuthContext(
        session_id="00000000-0000-0000-0000-000000000001",
        user_id="00000000-0000-0000-0000-000000000002",
        email="a@example.com",
        display_name="A",
        csrf_hash=security.token_hash("csrf-value"),
    )
    with pytest.raises(HTTPException) as exc:
        import asyncio

        asyncio.run(require_csrf(auth=auth, x_csrf_token=None, control_csrf=None))
    assert exc.value.status_code == 403

    import asyncio

    result = asyncio.run(require_csrf(auth=auth, x_csrf_token="csrf-value", control_csrf="csrf-value"))
    assert result is auth
