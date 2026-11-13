"""测试环境显式允许占位密钥；生产默认仍是 fail-closed。"""

from __future__ import annotations

import pytest

from app.settings import settings


@pytest.fixture(autouse=True)
def _allow_insecure_test_defaults():
    previous = settings.allow_insecure_defaults
    settings.allow_insecure_defaults = True
    yield
    settings.allow_insecure_defaults = previous
