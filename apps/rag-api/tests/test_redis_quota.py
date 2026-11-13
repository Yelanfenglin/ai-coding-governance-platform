"""A1a Redis 配额集成测试：需要真实 Redis 与 RAG_TEST_REDIS_URL。"""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest

from app.model_ai.gateway import QuotaBackendUnavailable, RedisQuota

REDIS_URL = os.environ.get("RAG_TEST_REDIS_URL", "")

pytestmark = pytest.mark.skipif(not REDIS_URL, reason="RAG_TEST_REDIS_URL 未设置")


def test_redis_quota_is_shared_across_instances_and_releases() -> None:
    key = f"a1a:test:{uuid.uuid4().hex}"

    async def scenario() -> None:
        first = RedisQuota(REDIS_URL, window_seconds=60)
        second = RedisQuota(REDIS_URL, window_seconds=60)
        try:
            assert await first.consume(key, 600, limit=1000) is True
            assert await second.consume(key, 500, limit=1000) is False
            assert await second.usage(key) == 600
            await first.release(key, 600)
            assert await second.usage(key) == 0
        finally:
            await first.aclose()
            await second.aclose()

    asyncio.run(scenario())


def test_redis_quota_window_expires() -> None:
    key = f"a1a:test:{uuid.uuid4().hex}"

    async def scenario() -> None:
        quota = RedisQuota(REDIS_URL, window_seconds=1)
        try:
            assert await quota.consume(key, 5, limit=10) is True
            await asyncio.sleep(1.2)
            assert await quota.usage(key) == 0
        finally:
            await quota.aclose()

    asyncio.run(scenario())


def test_unreachable_redis_raises_backend_unavailable() -> None:
    async def scenario() -> None:
        quota = RedisQuota("redis://127.0.0.1:1/0", window_seconds=60)
        with pytest.raises(QuotaBackendUnavailable):
            await quota.consume("a1a:test:down", 1, limit=10)
        await quota.aclose()

    asyncio.run(scenario())