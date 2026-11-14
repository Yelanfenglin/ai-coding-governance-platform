"""K4 定向重放 CLI。

默认 **dry-run**：只从本组 DLQ 读回死信、按 `failure_id` 去重、报告将要重放哪些消息；
加 `--execute` 才真正发送到该组专用 replay Topic（绝不回灌公共主 Topic，避免另一个
已经处理成功的消费组重复收到）。

选择维度：`--failure-id`、`--event-id`、`--source-offset topic:partition:offset`、`--limit`。

正文安全（计划 §7.3）：

- 死信自带信封时，校验收到的信封 hash 与 `envelope_sha256` 一致、`event_id` 与记录一致；
- 死信只有元数据时，按原 topic/partition/offset 重新读取源记录，核对 `record_sha256`
  与合约校验；源记录已被保留策略清除则**明确失败**，不凭空构造事件身份；
- 重放保留原 `event_id` 与正文，已经处理成功的事件在消费端按 `processed_events`
  no-op，不会重复计数。
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import logging
import sys
import uuid
from typing import Any

from ..settings import settings
from .consumer import PayloadError, decode_envelope
from .contracts import canonical_json, content_hash
from .dlq import dlq_topic, record_sha256, replay_topic

logger = logging.getLogger("kafka.replay")

try:  # 单测环境可以不装 broker 客户端
    from aiokafka import TopicPartition as _TopicPartition
except ImportError:  # pragma: no cover - 仅测试替身
    class _TopicPartition:
        def __init__(self, topic: str, partition: int) -> None:
            self.topic = topic
            self.partition = int(partition)

        def __hash__(self) -> int:
            return hash((self.topic, self.partition))

        def __eq__(self, other: object) -> bool:
            return (isinstance(other, _TopicPartition)
                    and other.topic == self.topic
                    and other.partition == self.partition)


class ReplayError(RuntimeError):
    """选中项无法安全重放；该条被跳过并计入 rejected。"""


def dedupe(failures: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """同一个 failure_id 只保留第一条（DLQ 与源 offset 非原子，允许重复死信）。"""
    seen: set[str] = set()
    kept: list[dict[str, Any]] = []
    for failure in failures:
        failure_id = str(failure.get("failure_id") or "")
        if not failure_id or failure_id in seen:
            continue
        seen.add(failure_id)
        kept.append(failure)
    return kept


def select(
    failures: list[dict[str, Any]],
    *,
    failure_ids: list[str] | None = None,
    event_ids: list[str] | None = None,
    source: str | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    chosen = dedupe(failures)
    if failure_ids:
        wanted = set(failure_ids)
        chosen = [f for f in chosen if str(f.get("failure_id")) in wanted]
    if event_ids:
        wanted_events = set(event_ids)
        chosen = [f for f in chosen if str(f.get("event_id")) in wanted_events]
    if source:
        topic, partition, offset = _parse_source(source)
        chosen = [
            f for f in chosen
            if (f.get("source_topic"), int(f.get("source_partition", -1)),
                int(f.get("source_offset", -1))) == (topic, partition, offset)
        ]
    if limit is not None:
        chosen = chosen[: max(0, int(limit))]
    return chosen


def _parse_source(source: str) -> tuple[str, int, int]:
    try:
        topic, partition, offset = source.rsplit(":", 2)
        return topic, int(partition), int(offset)
    except ValueError as exc:
        raise ReplayError(f"--source-offset must be topic:partition:offset, got {source!r}") from exc


def envelope_from_failure(failure: dict[str, Any]) -> dict[str, Any]:
    """死信自带信封时校验身份与 hash；不合法直接拒绝。"""
    envelope = failure.get("envelope")
    if not isinstance(envelope, dict):
        raise ReplayError("dead letter has no envelope")
    try:
        validated = decode_envelope(canonical_json(envelope).encode("utf-8"))
    except PayloadError as exc:
        raise ReplayError(f"stored envelope fails the contract: {exc}") from exc
    expected = failure.get("envelope_sha256")
    actual = content_hash(validated)
    if expected and str(expected) != actual:
        raise ReplayError("envelope hash mismatch (body was tampered with)")
    if failure.get("event_id") and str(failure["event_id"]) != validated["event_id"]:
        raise ReplayError("envelope event_id does not match the dead letter")
    return validated


async def _read_dlq(topic: str, *, idle_seconds: float) -> list[dict[str, Any]]:
    from aiokafka import AIOKafkaConsumer

    consumer = AIOKafkaConsumer(
        topic,
        bootstrap_servers=settings.kafka_bootstrap_servers,
        group_id=f"{settings.kafka_replay_reader_group_prefix}-{uuid.uuid4().hex[:8]}",
        enable_auto_commit=False,
        auto_offset_reset="earliest",
        consumer_timeout_ms=int(idle_seconds * 1000),
        client_id="replay-reader",
    )
    messages: list[dict[str, Any]] = []
    await consumer.start()
    try:
        while True:
            batch = await consumer.getmany(timeout_ms=int(idle_seconds * 1000))
            if not any(batch.values()):
                break
            for records in batch.values():
                for record in records:
                    try:
                        messages.append(json.loads((record.value or b"{}").decode("utf-8")))
                    except (UnicodeDecodeError, json.JSONDecodeError):
                        logger.warning("skipping unreadable DLQ record at %s@%s",
                                       record.partition, record.offset)
    finally:
        try:
            await consumer.stop()
        except BaseException:  # noqa: BLE001
            logger.warning("replay reader stop failed", exc_info=True)
    return messages


class _SourceReader:
    """按 topic/partition/offset 重新读取源记录（死信只有元数据时用）。"""

    def __init__(self) -> None:
        self._consumer: Any | None = None

    async def _ensure(self) -> Any:
        if self._consumer is None:
            from aiokafka import AIOKafkaConsumer

            consumer = AIOKafkaConsumer(
                bootstrap_servers=settings.kafka_bootstrap_servers,
                # 手动 assign，但仍给一个真实 group：group_id=None 时 aiokafka 的
                # NoGroup 协调器在 stop() 会抛 CancelledError。
                group_id=f"{settings.kafka_replay_reader_group_prefix}-source-"
                         f"{uuid.uuid4().hex[:8]}",
                enable_auto_commit=False,
                client_id="replay-source-reader",
            )
            await consumer.start()
            self._consumer = consumer
        return self._consumer

    async def read(self, topic: str, partition: int, offset: int) -> bytes:
        consumer = await self._ensure()
        tp = _TopicPartition(topic, int(partition))
        # aiokafka 0.12 的 assign() 是同步方法；await 它会抛 TypeError。
        assigned = consumer.assign([tp])
        if inspect.isawaitable(assigned):
            await assigned
        beginning = (await consumer.beginning_offsets([tp]))[tp]
        end = (await consumer.end_offsets([tp]))[tp]
        if not beginning <= int(offset) < end:
            raise ReplayError(
                f"source record {topic}:{partition}:{offset} is no longer retained")
        # seek() 同样是同步方法（aiokafka 0.12），不能直接 await。
        moved = consumer.seek(tp, int(offset))
        if inspect.isawaitable(moved):
            await moved
        record = await consumer.getone()
        if record is None or record.offset != int(offset):
            raise ReplayError(f"source record {topic}:{partition}:{offset} not readable")
        return record.value or b""

    async def close(self) -> None:
        consumer, self._consumer = self._consumer, None
        if consumer is not None:
            try:
                await asyncio.wait_for(consumer.stop(), timeout=10)
            except BaseException:  # noqa: BLE001 - 清理阶段的 CancelledError 不应影响结果
                logger.warning("source reader stop failed", exc_info=True)


async def resolve_body(failure: dict[str, Any], reader: _SourceReader) -> tuple[dict[str, Any], bytes]:
    """返回 (envelope, 源记录 bytes)；两种来源都必须通过身份/hash 校验。"""
    if isinstance(failure.get("envelope"), dict):
        envelope = envelope_from_failure(failure)
        return envelope, canonical_json(envelope).encode("utf-8")

    topic = failure.get("source_topic")
    if not topic:
        raise ReplayError("dead letter has neither envelope nor source position")
    record = await reader.read(topic, int(failure["source_partition"]),
                               int(failure["source_offset"]))
    expected = failure.get("record_sha256")
    if expected and record_sha256(record) != str(expected):
        raise ReplayError("source record hash mismatch; refusing to replay a different body")
    try:
        envelope = decode_envelope(record)
    except PayloadError as exc:
        raise ReplayError(f"source record still fails the contract: {exc}") from exc
    return envelope, record


async def _publish(topic: str, envelope: dict[str, Any], failure: dict[str, Any]) -> None:
    from aiokafka import AIOKafkaProducer

    replay_id = str(uuid.uuid4())
    producer = AIOKafkaProducer(
        bootstrap_servers=settings.kafka_bootstrap_servers,
        acks="all",
        enable_idempotence=True,
        client_id="replay-writer",
    )
    await producer.start()
    try:
        await asyncio.wait_for(
            producer.send_and_wait(
                topic,
                value=canonical_json(envelope).encode("utf-8"),
                key=f"{envelope['team_id']}:{envelope['aggregate_id']}".encode(),
                headers=[
                    ("replay_id", replay_id.encode("ascii")),
                    ("failure_id", str(failure.get("failure_id", "")).encode("ascii")),
                    ("original-topic", str(failure.get("source_topic", "")).encode("ascii")),
                    ("original-partition",
                     str(failure.get("source_partition", "")).encode("ascii")),
                    ("original-offset", str(failure.get("source_offset", "")).encode("ascii")),
                ],
            ),
            timeout=settings.kafka_dlq_send_timeout_seconds,
        )
    finally:
        try:
            await asyncio.wait_for(producer.stop(), timeout=settings.kafka_dlq_producer_stop_timeout_seconds)
        except Exception:  # noqa: BLE001
            logger.warning("replay producer stop failed", exc_info=True)


async def run(
    *,
    group: str,
    failure_ids: list[str] | None,
    event_ids: list[str] | None,
    source: str | None,
    limit: int | None,
    execute: bool,
) -> dict[str, Any]:
    dlq = dlq_topic(group)
    target = replay_topic(group)
    failures = await _read_dlq(dlq, idle_seconds=settings.kafka_replay_idle_seconds)
    chosen = select(failures, failure_ids=failure_ids, event_ids=event_ids,
                    source=source, limit=limit)

    result: dict[str, Any] = {
        "group": group,
        "dlq_topic": dlq,
        "replay_topic": target,
        "scanned": len(failures),
        "deduplicated": len(dedupe(failures)),
        "selected": len(chosen),
        "executed": bool(execute),
        "published": 0,
        "rejected": 0,
        "items": [],
    }
    if not execute:
        result["items"] = [
            {
                "failure_id": f.get("failure_id"),
                "event_id": f.get("event_id"),
                "error_category": f.get("error_category"),
                "source": f"{f.get('source_topic')}:{f.get('source_partition')}:{f.get('source_offset')}",
                "has_envelope": isinstance(f.get("envelope"), dict),
            }
            for f in chosen
        ]
        return result

    reader = _SourceReader()
    try:
        for failure in chosen:
            try:
                envelope, _record = await resolve_body(failure, reader)
                await _publish(target, envelope, failure)
            except ReplayError as exc:
                result["rejected"] += 1
                result["items"].append({
                    "failure_id": failure.get("failure_id"),
                    "event_id": failure.get("event_id"),
                    "rejected": str(exc),
                })
            else:
                result["published"] += 1
                result["items"].append({
                    "failure_id": failure.get("failure_id"),
                    "event_id": envelope["event_id"],
                    "published": True,
                })
    finally:
        await reader.close()
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Kafka DLQ targeted replay")
    parser.add_argument("--group", choices=["stats", "activity"], required=True)
    parser.add_argument("--failure-id", action="append", default=None)
    parser.add_argument("--event-id", action="append", default=None)
    parser.add_argument("--source-offset", default=None,
                        help="topic:partition:offset")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--execute", action="store_true",
                        help="actually publish to the group replay topic (default: dry-run)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    result = asyncio.run(run(
        group=args.group,
        failure_ids=args.failure_id,
        event_ids=args.event_id,
        source=args.source_offset,
        limit=args.limit,
        execute=args.execute,
    ))
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0 if result["rejected"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
