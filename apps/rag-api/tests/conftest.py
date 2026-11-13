"""测试 harness：未配置 key 时允许匿名调用，但保留真实鉴权语义供 auth 测试覆盖。

生产行为不变：`require_api_scope` 在无任何 key 时 fail-closed（401）。
"""

from __future__ import annotations

import pytest

from app import dependencies
from app.auth_scope import ApiScope


@pytest.fixture(autouse=True)
def _scope_bypass_for_routes(monkeypatch):
    real = dependencies.authenticate

    async def fake_authenticate(*, settings, session_factory, supplied):
        configured = getattr(settings, "api_key", "")
        reveal = getattr(configured, "get_secret_value", None)
        if callable(reveal):
            configured = reveal()
        if supplied is None and not str(configured or ""):
            # 仅测试环境：路由用例不关心鉴权时给 platform scope。
            return ApiScope("platform")
        return await real(
            settings=settings, session_factory=session_factory, supplied=supplied
        )

    monkeypatch.setattr(dependencies, "authenticate", fake_authenticate)
