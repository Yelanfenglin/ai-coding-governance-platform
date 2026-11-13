"""A1a 模型网关：配额、调用记录与故障回退。"""

from __future__ import annotations

import asyncio

import pytest

from app.model_ai.gateway import (
    InMemoryQuota,
    ModelCall,
    ModelGateway,
    QuotaBackendUnavailable,
    QuotaExceeded,
    RedisQuota,
    build_quota_backend,
    estimate_tokens,
)
from app.model_ai.llm import GenerationContext, GenerationResult


class _Provider:
    def __init__(self, *, result: GenerationResult | None = None,
                 error: Exception | None = None) -> None:
        self.result = result or GenerationResult(answer="ok", model_id="test-model")
        self.error = error
        self.calls = 0

    @property
    def model_id(self) -> str:
        return "test-model"

    async def generate(self, question: str, contexts: list) -> GenerationResult:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.result


def _contexts() -> list[GenerationContext]:
    return [GenerationContext(source_id="s1", text="x" * 400)]


def _gateway(provider: _Provider, *, limit: int = 10_000, quota=None, records=None):
    recorder = records.append if records is not None else None
    return ModelGateway(
        provider, quota=quota or InMemoryQuota(), token_limit=limit, recorder=recorder
    )


def test_gateway_passes_through_and_records_ok() -> None:
    provider = _Provider()
    records: list[ModelCall] = []
    gateway = _gateway(provider, records=records)

    result = asyncio.run(gateway.generate("question", _contexts()))

    assert result.answer == "ok" and provider.calls == 1
    assert len(records) == 1
    call = records[0]
    assert call.outcome == "ok" and call.model_id == "test-model"
    assert call.scope == "global" and call.latency_ms >= 0
    assert call.prompt_tokens > 0 and call.total_tokens >= call.prompt_tokens


def test_quota_exceeded_does_not_call_provider() -> None:
    provider = _Provider()
    quota = InMemoryQuota()
    assert asyncio.run(quota.consume("global", 9_990, limit=10_000))
    gateway = ModelGateway(provider, quota=quota, token_limit=10_000)

    with pytest.raises(QuotaExceeded) as exc:
        asyncio.run(gateway.generate("question", _contexts()))

    assert provider.calls == 0
    assert exc.value.scope == "global" and exc.value.limit == 10_000


def test_provider_error_releases_quota_and_records_error() -> None:
    provider = _Provider(error=RuntimeError("boom"))
    quota = InMemoryQuota()
    records: list[ModelCall] = []
    gateway = ModelGateway(provider, quota=quota, token_limit=10_000,
                           recorder=records.append)

    with pytest.raises(RuntimeError, match="boom"):
        asyncio.run(gateway.generate("question", _contexts()))

    assert asyncio.run(quota.usage("global")) == 0, "provider 故障不应消耗配额"
    assert records[0].outcome == "error"
    assert records[0].error_reason == "RuntimeError"


def test_degraded_generation_is_recorded_as_degraded() -> None:
    provider = _Provider(result=GenerationResult(
        answer=None, model_id="test-model", degraded=True, retrieval_only=True,
        degradation_reason="timeout"))
    records: list[ModelCall] = []
    gateway = _gateway(provider, records=records)

    result = asyncio.run(gateway.generate("question", _contexts()))

    assert result.retrieval_only is True
    assert records[0].outcome == "degraded"


def test_in_memory_quota_boundary() -> None:
    quota = InMemoryQuota()
    assert asyncio.run(quota.consume("k", 6, limit=10)) is True
    assert asyncio.run(quota.consume("k", 4, limit=10)) is True
    assert asyncio.run(quota.consume("k", 1, limit=10)) is False
    assert asyncio.run(quota.usage("k")) == 10
    asyncio.run(quota.release("k", 3))
    assert asyncio.run(quota.usage("k")) == 7


def test_build_quota_backend_falls_back_to_memory() -> None:
    assert isinstance(build_quota_backend({}, backend="memory"), InMemoryQuota)
    fallback = build_quota_backend({}, backend="redis", redis_url="")
    assert isinstance(fallback, InMemoryQuota), "Redis 配置缺失时必须回退 memory"


def test_redis_quota_without_url_raises() -> None:
    with pytest.raises(QuotaBackendUnavailable):
        RedisQuota("")


def test_estimate_tokens_is_bounded() -> None:
    assert estimate_tokens("") == 0
    assert estimate_tokens("a") >= 1
    assert estimate_tokens("a" * 400) == 100

class _BrokenQuota:
    async def consume(self, key: str, tokens: int, *, limit: int) -> bool:
        raise QuotaBackendUnavailable("redis down")

    async def release(self, key: str, tokens: int) -> None:
        raise QuotaBackendUnavailable("redis down")

    async def usage(self, key: str) -> int:
        raise QuotaBackendUnavailable("redis down")


def test_runtime_quota_outage_falls_back_to_memory() -> None:
    provider = _Provider()
    records: list[ModelCall] = []
    gateway = _gateway(provider, quota=_BrokenQuota(), records=records)

    first = asyncio.run(gateway.generate("question", _contexts()))
    second = asyncio.run(gateway.generate("question", _contexts()))

    assert first.answer == "ok" and second.answer == "ok"
    assert provider.calls == 2, "Redis 故障不能拖死主链路"
    assert [call.outcome for call in records] == ["ok", "ok"]
def test_zero_limit_means_unlimited_not_zero_quota() -> None:
    """0 = 关闭配额（不限制），不是"零配额全拒"；语义用测试锁住。"""
    provider = _Provider()
    quota = InMemoryQuota()
    gateway = ModelGateway(provider, quota=quota, token_limit=0)

    result = asyncio.run(gateway.generate("question", _contexts()))

    assert result.answer == "ok" and provider.calls == 1
    assert asyncio.run(quota.usage("global")) == 0, "limit=0 时不应扣配额"
    records_again = asyncio.run(gateway.generate("question", _contexts()))
    assert records_again.answer == "ok" and provider.calls == 2