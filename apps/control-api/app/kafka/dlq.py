"""K4 死信（DLQ）消息：构造、稳定标识与发布。

规则（对应计划 §7.2）：

- `failure_id` 由「失败消费组 + 源 topic/partition/offset」确定性生成，重复写死信可被
  重放工具按它去重；
- 只有通过合约校验的信封才随死信一起保存（供定向 replay）；非法 JSON、未知
  `schema_version`、超限等失败**只保存元数据**（长度 + SHA-256），不带原始正文；
- 错误详情只用本模块的固定文案，不复用可能含消息正文的异常文本；
- 发布顺序：DLQ `send_and_wait` 拿到 ACK 之后，调用方才允许提交源分区 offset。
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from ..settings import settings
from .contracts import canonical_json, content_hash

logger = logging.getLogger("kafka.dlq")

_NAMESPACE = uuid.UUID("2b7c9f31-4d5a-5e6b-8a1c-0f2d3e4a5b6c")

#: 固定错误类别 -> 固定文案（不拼接异常信息，避免把消息正文带进死信）。
ERROR_CATEGORIES: dict[str, str] = {
    "contract": "payload failed the integration contract",
    "conflict": "same event_id arrived with different content",
    "retry_exhausted": "handling failed after the bounded retry budget",
}


def _split_version(topic: str) -> str:
    return topic[: -len(".v1")] if topic.endswith(".v1") else topic


def dlq_topic(group_key: str, base_topic: str | None = None) -> str:
    return f"{_split_version(base_topic or settings.kafka_topic)}.{group_key}.dlq.v1"


def replay_topic(group_key: str, base_topic: str | None = None) -> str:
    return f"{_split_version(base_topic or settings.kafka_topic)}.{group_key}.replay.v1"


def failure_id_for(
    *, consumer_id: str, source_topic: str, source_partition: int, source_offset: int
) -> str:
    """同一条源记录在同一个消费组里永远得到同一个 failure_id。"""
    name = f"{consumer_id}:{source_topic}:{int(source_partition)}:{int(source_offset)}"
    return str(uuid.uuid5(_NAMESPACE, name))


def build_failure(
    *,
    consumer_id: str,
    source_topic: str,
    source_partition: int,
    source_offset: int,
    category: str,
    error_class: str,
    attempts: int,
    record: bytes,
    envelope: dict[str, Any] | None,
) -> dict[str, Any]:
    """构造死信正文；`envelope` 仅在合约校验通过时传入。"""
    if category not in ERROR_CATEGORIES:
        raise ValueError(f"unknown error category: {category}")
    moment = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    failure: dict[str, Any] = {
        "failure_id": failure_id_for(
            consumer_id=consumer_id,
            source_topic=source_topic,
            source_partition=source_partition,
            source_offset=source_offset,
        ),
        "failed_consumer": consumer_id,
        "source_topic": source_topic,
        "source_partition": int(source_partition),
        "source_offset": int(source_offset),
        "event_id": envelope["event_id"] if envelope else None,
        "error_category": category,
        "error_class": error_class,
        "error_detail": ERROR_CATEGORIES[category],
        "attempts": int(attempts),
        "first_failed_at": moment,
        "last_failed_at": moment,
        "record_bytes": len(record),
        "record_sha256": hashlib.sha256(record).hexdigest(),
    }
    if envelope is not None:
        failure["envelope"] = envelope
        failure["envelope_sha256"] = content_hash(envelope)
    return failure


def record_sha256(record: bytes) -> str:
    return hashlib.sha256(record).hexdigest()


async def _bounded_stop(producer: Any) -> None:
    timeout = max(0.5, float(settings.kafka_dlq_producer_stop_timeout_seconds))
    try:
        await asyncio.wait_for(producer.stop(), timeout=timeout)
    except TimeoutError:
        logger.warning("dlq producer.stop() exceeded %.1fs; abandoning instance", timeout)
    except Exception:  # noqa: BLE001 - 关闭失败不影响主流程
        logger.warning("dlq producer.stop() failed; abandoning instance", exc_info=True)


class DlqPublisher:
    """把死信写到本组 DLQ Topic；不可用时抛错，调用方应暂停分区而不是跳过消息。"""

    def __init__(self, *, topic: str, producer_factory: Any | None = None) -> None:
        self._topic = topic
        self._producer_factory = producer_factory or self._default_producer
        self._producer: Any | None = None

    def _default_producer(self) -> Any:
        from aiokafka import AIOKafkaProducer

        return AIOKafkaProducer(
            bootstrap_servers=settings.kafka_bootstrap_servers,
            acks="all",
            enable_idempotence=True,
            client_id=f"{settings.kafka_relay_worker_id}-dlq",
        )

    async def _ensure(self) -> Any:
        if self._producer is not None:
            return self._producer
        producer = self._producer_factory()
        try:
            await asyncio.wait_for(
                producer.start(), timeout=settings.kafka_dlq_producer_start_timeout_seconds
            )
        except BaseException:
            await _bounded_stop(producer)
            raise
        self._producer = producer
        return producer

    async def publish(self, failure: dict[str, Any]) -> None:
        producer = await self._ensure()
        try:
            await asyncio.wait_for(
                producer.send_and_wait(
                    self._topic,
                    value=canonical_json(failure).encode("utf-8"),
                    key=str(failure["failure_id"]).encode("utf-8"),
                ),
                timeout=settings.kafka_dlq_send_timeout_seconds,
            )
        except BaseException:
            # 发送超时/失败：Broker 可能已收到，但未确认前不能让源 offset 前进。
            await self._reset()
            raise

    async def _reset(self) -> None:
        producer, self._producer = self._producer, None
        if producer is not None:
            await _bounded_stop(producer)

    async def close(self) -> None:
        await self._reset()
