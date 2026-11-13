"""模型网关：统一治理 LLM 调用（配额 + 调用记录 + 失败分类）。

不重写 provider——包一层 `LLMProvider`，保持 `generate(question, contexts)` 签名不变，
rag_service 零侵入。默认 `llm_token_quota=0` 时不会包装，行为与之前完全一致。

配额 key 由 `scope` 决定。rag-api 目前是单租户（`QueryRequest` 只有 product/version），
默认 `global`；将来把 team_id 传进 scope 即可按团队限流，不需要改网关。

后端可插拔：
- `memory`：进程内计数，单实例够用；
- `redis`：`redis.asyncio` 惰性导入，多副本共享窗口；连不上/未安装时回退 memory
  （配额是保护措施，不能因为 Redis 挂了把主链路也拖死）。
"""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

from .llm import GenerationContext, GenerationResult, LLMProvider

logger = logging.getLogger(__name__)

type CallOutcome = Literal["ok", "degraded", "error"]


class QuotaExceeded(RuntimeError):
    """配额不足；调用方应按 429 处理，而不是当成 provider 故障降级。"""

    def __init__(self, scope: str, used: int, requested: int, limit: int) -> None:
        self.scope = scope
        self.used = used
        self.requested = requested
        self.limit = limit
        super().__init__(
            f"quota exceeded for {scope}: used={used} requested={requested} limit={limit}"
        )


class QuotaBackendUnavailable(RuntimeError):
    """Redis 后端不可用；主流程应回退 memory 而不是失败。"""


@dataclass(frozen=True, slots=True)
class ModelCall:
    """一次模型调用的治理记录；不含 prompt/answer 正文。"""

    scope: str
    model_id: str
    outcome: CallOutcome
    latency_ms: float
    prompt_tokens: int
    completion_tokens: int
    error_reason: str | None = None

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


@runtime_checkable
class QuotaBackend(Protocol):
    async def consume(self, key: str, tokens: int, *, limit: int) -> bool: ...

    async def release(self, key: str, tokens: int) -> None: ...

    async def usage(self, key: str) -> int: ...


class InMemoryQuota:
    """进程内窗口计数；单实例/测试用。"""

    def __init__(self) -> None:
        self._used: dict[str, int] = {}

    async def consume(self, key: str, tokens: int, *, limit: int) -> bool:
        current = self._used.get(key, 0)
        if tokens > 0 and current + tokens > limit:
            return False
        self._used[key] = current + max(0, tokens)
        return True

    async def release(self, key: str, tokens: int) -> None:
        self._used[key] = max(0, self._used.get(key, 0) - max(0, tokens))

    async def usage(self, key: str) -> int:
        return self._used.get(key, 0)


class RedisQuota:
    """Redis 固定窗口计数。`INCRBY` + `EXPIRE`，超限回滚。"""

    def __init__(self, url: str, *, window_seconds: int = 3600) -> None:
        try:
            from redis.asyncio import Redis  # noqa: PLC0415 - 可选依赖，惰性导入
        except ImportError as exc:  # pragma: no cover - 取决于部署
            raise QuotaBackendUnavailable("redis package is not installed") from exc
        if not url:
            raise QuotaBackendUnavailable("redis url is empty")
        self._client = Redis.from_url(url, decode_responses=True)
        self._window = max(1, int(window_seconds))

    async def consume(self, key: str, tokens: int, *, limit: int) -> bool:
        try:
            value = int(await self._client.incrby(key, max(0, tokens)))
            if value == max(0, tokens):
                await self._client.expire(key, self._window)
            if value > limit:
                await self._client.decrby(key, max(0, tokens))
                return False
            return True
        except Exception as exc:  # noqa: BLE001 - 连接类错误统一转可识别异常
            raise QuotaBackendUnavailable(type(exc).__name__) from exc

    async def release(self, key: str, tokens: int) -> None:
        try:
            await self._client.decrby(key, max(0, tokens))
        except Exception as exc:  # noqa: BLE001
            raise QuotaBackendUnavailable(type(exc).__name__) from exc

    async def usage(self, key: str) -> int:
        try:
            return int(await self._client.get(key) or 0)
        except Exception as exc:  # noqa: BLE001
            raise QuotaBackendUnavailable(type(exc).__name__) from exc

    async def aclose(self) -> None:
        close = getattr(self._client, "aclose", None)
        if callable(close):
            await close()


def estimate_tokens(text: str) -> int:
    """粗估 token（4 字符≈1 token）；只用于配额，不用于计费。"""
    return max(1, len(text) // 4) if text else 0


def _context_text(contexts: Sequence[GenerationContext]) -> str:
    parts: list[str] = []
    for context in contexts:
        text = getattr(context, "text", None)
        if isinstance(text, str):
            parts.append(text)
        elif isinstance(context, Mapping) and isinstance(context.get("text"), str):
            parts.append(str(context["text"]))
    return "\n".join(parts)


class ModelGateway:
    """包一层 provider，做配额与记录；对外就是 `LLMProvider`。"""

    def __init__(
        self,
        provider: LLMProvider,
        *,
        quota: QuotaBackend,
        token_limit: int,
        scope: str = "global",
        recorder=None,
    ) -> None:
        self._provider = provider
        self._quota = quota
        self._limit = max(0, int(token_limit))
        self._scope = scope
        self._recorder = recorder

    @property
    def model_id(self) -> str:
        return self._provider.model_id

    async def aclose(self) -> None:
        close = getattr(self._provider, "aclose", None)
        if callable(close):
            await close()

    async def generate(
        self,
        question: str,
        contexts: Sequence[GenerationContext],
    ) -> GenerationResult:
        prompt_tokens = estimate_tokens(question) + estimate_tokens(_context_text(contexts))
        reserved = False
        if self._limit > 0:
            reserved = await self._consume(prompt_tokens, limit=self._limit)
            if not reserved:
                used = await self._usage()
                raise QuotaExceeded(self._scope, used, prompt_tokens, self._limit)

        started = time.monotonic()
        try:
            result = await self._provider.generate(question, contexts)
        except Exception as exc:
            # provider 失败不烧配额：配额是防滥用，不该被故障放大成长期不可用。
            if reserved:
                await self._release(prompt_tokens)
            self._record(ModelCall(
                scope=self._scope, model_id=self.model_id, outcome="error",
                latency_ms=(time.monotonic() - started) * 1000.0,
                prompt_tokens=prompt_tokens, completion_tokens=0,
                error_reason=type(exc).__name__,
            ))
            raise

        completion_tokens = estimate_tokens(result.answer or "")
        if self._limit > 0 and completion_tokens:
            # 输出的增量在成功后补扣；超出部分不阻断本次已完成的调用。
            await self._consume(completion_tokens, limit=2**62)
        self._record(ModelCall(
            scope=self._scope, model_id=result.model_id or self.model_id,
            outcome="degraded" if result.retrieval_only else "ok",
            latency_ms=(time.monotonic() - started) * 1000.0,
            prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
        ))
        return result

    async def _consume(self, tokens: int, *, limit: int) -> bool:
        try:
            return await self._quota.consume(self._scope, tokens, limit=limit)
        except QuotaBackendUnavailable as exc:
            self._degrade_quota(exc)
            return await self._quota.consume(self._scope, tokens, limit=limit)

    async def _release(self, tokens: int) -> None:
        try:
            await self._quota.release(self._scope, tokens)
        except QuotaBackendUnavailable as exc:
            self._degrade_quota(exc)

    async def _usage(self) -> int:
        try:
            return await self._quota.usage(self._scope)
        except QuotaBackendUnavailable as exc:
            self._degrade_quota(exc)
            return await self._quota.usage(self._scope)

    def _degrade_quota(self, exc: QuotaBackendUnavailable) -> None:
        """Redis 运行期故障：切回进程内计数，治理层不能拖死主链路。"""
        logger.warning("quota backend degraded (%s); falling back to memory", exc)
        self._quota = InMemoryQuota()

    def _record(self, call: ModelCall) -> None:
        if self._recorder is not None:
            self._recorder(call)
        logger.info(
            "model_call scope=%s model=%s outcome=%s latency_ms=%.1f prompt_tokens=%d "
            "completion_tokens=%d error=%s",
            call.scope, call.model_id, call.outcome, call.latency_ms,
            call.prompt_tokens, call.completion_tokens, call.error_reason,
        )


def build_quota_backend(
    settings: object,
    *,
    backend: str = "memory",
    redis_url: str = "",
    window_seconds: int = 3600,
) -> QuotaBackend:
    """构造配额后端；Redis 不可用时回退 memory，不让治理层拖垮主链路。"""
    if backend == "redis":
        try:
            return RedisQuota(redis_url, window_seconds=window_seconds)
        except QuotaBackendUnavailable as exc:
            logger.warning("redis quota unavailable (%s); falling back to memory", exc)
    return InMemoryQuota()
