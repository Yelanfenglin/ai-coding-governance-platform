"""A1a Redis 配额真实链路验收。

前置：Redis 可达（compose 内 `redis://redis:6379/0`，宿主机默认 `redis://127.0.0.1:6379/0`）。
覆盖：跨实例共享窗口、超限拒绝、释放、窗口过期、Redis 运行期故障回退 memory。
"""

from __future__ import annotations

import argparse
import asyncio
import os
import uuid

import redis.asyncio as redis_async
from app.model_ai.gateway import (
    InMemoryQuota,
    ModelGateway,
    QuotaExceeded,
    RedisQuota,
)
from app.model_ai.llm import GenerationResult


class _Provider:
    """最小 LLM provider，只用于验证网关治理层，不调用真实模型。"""

    model_id = "fake-model"

    def __init__(self) -> None:
        self.calls = 0

    async def generate(self, question: str, contexts: list) -> GenerationResult:
        self.calls += 1
        return GenerationResult(answer="ok", model_id=self.model_id)


def _contexts() -> list:
    return [{"source_id": "s1", "text": "x" * 400}]


async def _check_shared_window(url: str) -> tuple[bool, str]:
    key = f"a1a:verify:{uuid.uuid4().hex}"
    first = RedisQuota(url, window_seconds=60)
    second = RedisQuota(url, window_seconds=60)
    try:
        ok_first = await first.consume(key, 600, limit=1000)
        over = await second.consume(key, 500, limit=1000)
        used = await second.usage(key)
        shared = ok_first and over is False and used == 600
        await first.release(key, 600)
        released = await second.usage(key) == 0
        await redis_async.from_url(url).delete(key)
        return shared and released, f"shared={shared} released={released} used={used}"
    finally:
        await first.aclose()
        await second.aclose()


async def _check_window_expiry(url: str) -> tuple[bool, str]:
    key = f"a1a:verify:{uuid.uuid4().hex}"
    quota = RedisQuota(url, window_seconds=1)
    try:
        allowed = await quota.consume(key, 5, limit=10)
        await asyncio.sleep(1.2)
        remaining = await quota.usage(key)
        return allowed and remaining == 0, f"allowed={allowed} after_ttl={remaining}"
    finally:
        await quota.aclose()


async def _check_runtime_fallback() -> tuple[bool, str]:
    provider = _Provider()
    gateway = ModelGateway(
        provider,
        quota=RedisQuota("redis://127.0.0.1:1/0", window_seconds=60),
        token_limit=1000,
    )
    try:
        result = await gateway.generate("question", _contexts())
        # 第二次调用必须已经在 memory 后端上继续工作。
        second = await gateway.generate("question", _contexts())
        ok = (
            result.answer == "ok"
            and second.answer == "ok"
            and provider.calls == 2
            and isinstance(gateway._quota, InMemoryQuota)
        )
        return ok, f"calls={provider.calls} quota={type(gateway._quota).__name__}"
    except QuotaExceeded as exc:  # pragma: no cover - 失败时给出原因
        return False, f"quota unexpectedly exceeded: {exc}"
    finally:
        await gateway.aclose()


async def main_async(url: str) -> int:
    client = redis_async.from_url(url)
    await client.ping()
    await client.aclose()
    print(f"PASS  redis reachable: {url}")

    checks: list[tuple[str, tuple[bool, str]]] = []
    checks.append(("shared window + release", await _check_shared_window(url)))
    checks.append(("window expiry", await _check_window_expiry(url)))
    checks.append(("runtime fallback to memory", await _check_runtime_fallback()))

    failed = 0
    for label, (ok, detail) in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {label}: {detail}")
        failed += 0 if ok else 1
    if failed:
        print("\n=== A1a Redis quota FAILED ===")
        return 1
    print("\n=== A1a Redis quota PASSED ===")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--redis-url",
        default=os.environ.get("REDIS_URL", "redis://127.0.0.1:6379/0"),
    )
    args = parser.parse_args()
    return asyncio.run(main_async(args.redis_url))


if __name__ == "__main__":
    raise SystemExit(main())
