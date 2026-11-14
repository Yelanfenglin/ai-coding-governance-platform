"""K3 消费者运行时：手动提交位点 + 幂等投影。

规则（对应计划 §4.3 / §5.4）：

1. `enable_auto_commit=False`，位点只在 **PG 事务提交成功之后**前进；
2. 一条消息的事务里同时写 `processed_events` 收件记录与业务投影，二者同生共死；
3. 重复消息（同 `event_id`、同内容）跳过业务更新；同 ID 不同内容进死信台账；
4. 同一分区顺序处理，不同分区互不影响；
5. `auto_offset_reset='none'`，新消费组在 `on_partitions_assigned` 里 `seek_to_beginning`
   显式初始化（否则首次 poll 直接抛 `NoOffsetForPartitionError`）；
6. PG/网络整体不可用时**不推进位点**、把分区退回该消息，等恢复后重放同一批。

永久失败（合约错误、内容冲突、重试用尽）写入 `control_lab.consumer_dead_letters`，
写成功后才推进位点。K4 会把这份台账换成 DLQ topic + 定向 replay。
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import logging
import signal
import sys
import time
from collections.abc import Awaitable, Callable
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from ..settings import settings
from . import telemetry
from .contracts import MAX_ENVELOPE_BYTES, ContractError, content_hash, validate_envelope
from .dlq import DlqPublisher, build_failure, dlq_topic, replay_topic
from .projections import apply_ticket_activity, apply_ticket_stats

logger = logging.getLogger("kafka.consumer")

try:  # 单测环境可以不带 broker 客户端；镜像内一定有
    from aiokafka import OffsetAndMetadata
    from aiokafka.errors import NoOffsetForPartitionError
except ImportError:  # pragma: no cover
    OffsetAndMetadata = None  # type: ignore[assignment]

    class NoOffsetForPartitionError(Exception):
        """测试替身；真实异常来自 aiokafka.errors。"""

Handler = Callable[[AsyncSession, dict[str, Any]], Awaitable[None]]

_INSERT_PROCESSED = text(
    """
insert into control.processed_events (consumer_id, event_id, schema_version, payload_hash)
values (:consumer, (:event_id)::uuid, :version, :hash)
on conflict (consumer_id, event_id) do nothing
returning event_id
"""
)

_SELECT_HASH = text(
    """
select payload_hash from control.processed_events
where consumer_id = :consumer and event_id = (:event_id)::uuid
"""
)

_DEAD_LETTER = text(
    """
insert into control_lab.consumer_dead_letters
    (consumer_id, event_id, failure_id, source_topic, source_partition, source_offset,
     reason, payload)
values (:consumer, (:event_id)::uuid, (:failure_id)::uuid, :source_topic,
        :source_partition, :source_offset, :reason, (:payload)::jsonb)
on conflict (consumer_id, failure_id) where failure_id is not null do update
set reason = excluded.reason, payload = excluded.payload
"""
)

class PayloadError(ValueError):
    """消息不满足合约；不可重试，直接进死信。"""


class PayloadConflict(ValueError):
    """同 event_id 但内容与已处理记录不同；不可重试，直接进死信。"""


def decode_envelope(raw: bytes) -> dict[str, Any]:
    """解码并做**严格**合约校验；失败抛 `PayloadError`（永久错误）。

    校验规则集中在 `contracts.validate_envelope`：未知根字段、未知 payload 字段、
    非法 timestamp 都会被拒绝，避免把可能夹带正文的扩展字段写进死信。
    """
    if not raw:
        raise PayloadError("empty message")
    if len(raw) > MAX_ENVELOPE_BYTES:
        raise PayloadError("message exceeds size cap")
    try:
        envelope = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PayloadError("message is not valid UTF-8 JSON") from exc
    try:
        return validate_envelope(envelope)
    except ContractError as exc:
        raise PayloadError(str(exc)) from exc


def _is_store_unavailable(exc: BaseException) -> bool:
    """连接级故障：不推进位点、退避后重放，不算「坏消息」。"""
    if isinstance(exc, (OperationalError, InterfaceError, DBAPIError, ConnectionError, OSError)):
        return True
    return isinstance(exc, (TimeoutError, asyncio.TimeoutError))


def _backoff_seconds(attempt: int) -> float:
    return float(min(2 ** max(0, attempt - 1), settings.kafka_consumer_retry_max_backoff_seconds))


class EventConsumer:
    def __init__(
        self,
        *,
        group_id: str,
        handler: Handler,
        session_factory: async_sessionmaker[AsyncSession],
        group_key: str = "stats",
        consumer_factory: Callable[[], Any] | None = None,
        dlq_publisher: DlqPublisher | None = None,
        topic: str | None = None,
        worker_id: str | None = None,
        max_records: int | None = None,
        max_attempts: int = 4,
    ) -> None:
        self._group_id = group_id
        self._group_key = group_key
        self._handler = handler
        self._session_factory = session_factory
        self._factory = consumer_factory or self._default_factory
        self._base_topic = topic or settings.kafka_topic
        self._topic = self._base_topic
        # 只订阅「主 Topic + 本组 replay Topic」：重放不能回流公共主 Topic，
        # 否则另一个已经处理成功的消费组会重复收到。
        self._replay_topic = replay_topic(group_key, self._base_topic)
        self._dlq_topic = dlq_topic(group_key, self._base_topic)
        self._publisher = dlq_publisher or DlqPublisher(topic=self._dlq_topic)
        self._worker_id = worker_id or group_id
        self._max_records = int(max_records or settings.kafka_consumer_max_poll_records)
        self._max_attempts = max(1, int(max_attempts))
        # 故障注入：仅测试用，默认 0。
        self._handler_delay = max(0, int(settings.kafka_consumer_handler_delay_ms)) / 1000
        self._consumer: Any | None = None
        self._assigned: set[Any] = set()
        # 预置 0：没流量时面板也显示 0，而不是 No data。
        for outcome in ("applied", "duplicate", "dead"):
            telemetry.seed("kafka_events_handled_total", outcome=outcome, group=group_id)
        for name in ("kafka_offset_commits_total", "kafka_rebalances_total",
                     "kafka_consumer_paused_total"):
            telemetry.seed(name, group=group_id)

    def _default_factory(self) -> Any:
        from aiokafka import AIOKafkaConsumer

        return AIOKafkaConsumer(
            self._topic,
            self._replay_topic,
            bootstrap_servers=settings.kafka_bootstrap_servers,
            group_id=self._group_id,
            client_id=self._worker_id,
            # 位点由业务提交驱动，绝不让客户端自动提交。
            enable_auto_commit=False,
            # 新组必须显式初始化，否则首次 poll 抛 NoOffsetForPartitionError。
            auto_offset_reset="none",
            # 背压：限制一次拉取的条数与字节数（计划 §6.3）。
            max_poll_records=self._max_records,
            fetch_max_bytes=settings.kafka_consumer_fetch_max_bytes,
            max_partition_fetch_bytes=settings.kafka_consumer_max_partition_fetch_bytes,
            max_poll_interval_ms=settings.kafka_consumer_max_poll_interval_ms,
            session_timeout_ms=settings.kafka_consumer_session_timeout_ms,
            heartbeat_interval_ms=settings.kafka_consumer_heartbeat_interval_ms,
            rebalance_timeout_ms=settings.kafka_consumer_rebalance_timeout_ms,
        )

    # ---- 生命周期 -------------------------------------------------------
    async def start(self) -> Any:
        if self._consumer is not None:
            return self._consumer
        consumer = self._factory()
        owner = self
        listener = None
        try:
            from aiokafka import ConsumerRebalanceListener
        except ImportError:  # pragma: no cover - 单测环境可不装 broker 客户端
            logger.warning("aiokafka missing; rebalance callbacks disabled")
        else:

            class _Listener(ConsumerRebalanceListener):
                async def on_partitions_revoked(self, revoked: list[Any]) -> None:
                    owner._on_revoked(revoked)

                async def on_partitions_assigned(self, assigned: list[Any]) -> None:
                    await owner._on_assigned(assigned)

            listener = _Listener()

        self._consumer = consumer
        consumer.subscribe([self._topic, self._replay_topic], listener=listener)
        await consumer.start()
        return consumer

    async def stop(self) -> None:
        consumer, self._consumer = self._consumer, None
        self._assigned.clear()
        if consumer is not None:
            try:
                await asyncio.wait_for(consumer.stop(), timeout=10)
            except Exception:  # noqa: BLE001 - 关闭失败不影响退出
                logger.warning("consumer.stop() failed", exc_info=True)
        await self._publisher.close()

    async def _on_assigned(self, partitions: list[Any]) -> None:
        # 只记录归属；位点在 poll 前统一初始化。在 rebalance 回调里 seek 会被
        # 随后的位点解析覆盖，实测仍会抛 NoOffsetForPartitionError。
        for tp in partitions:
            self._assigned.add(tp)
        telemetry.inc("kafka_rebalances_total", group=self._group_id)
        logger.info("partitions assigned: %s", partitions)

    def _on_revoked(self, partitions: list[Any]) -> None:
        for tp in partitions:
            self._assigned.discard(tp)
        if partitions:
            telemetry.inc("kafka_rebalances_total", group=self._group_id)
        logger.info("partitions revoked: %s", partitions)

    # ---- 主循环 ---------------------------------------------------------
    async def poll_once(self, *, timeout_ms: int = 1000) -> dict[str, int]:
        consumer = await self.start()
        stats = {"messages": 0, "applied": 0, "duplicate": 0, "dead": 0,
                 "committed": 0, "paused": 0}
        await self._ensure_positions(consumer)
        try:
            batches = await consumer.getmany(
                timeout_ms=timeout_ms, max_records=self._max_records)
        except NoOffsetForPartitionError:
            # 分配与位点解析之间的竞态：初始化后下一轮再拉。
            await self._ensure_positions(consumer)
            stats["paused"] = 1
            return stats
        paused: list[tuple[Any, int]] = []
        for tp, messages in batches.items():
            if not messages:
                continue
            last_offset: int | None = None
            failed_at: int | None = None
            for message in messages:
                stats["messages"] += 1
                started_at = time.perf_counter()
                try:
                    outcome = await self._handle(message)
                except Exception:  # noqa: BLE001 - DLQ/存储不可用：只暂停这个分区
                    stats["paused"] = 1
                    telemetry.inc("kafka_consumer_paused_total", group=self._group_id)
                    failed_at = message.offset
                    break
                telemetry.observe(
                    "kafka_event_handle_seconds", time.perf_counter() - started_at,
                    group=self._group_id)
                telemetry.inc(
                    "kafka_events_handled_total", outcome=outcome, group=self._group_id)
                stats[outcome] += 1
                last_offset = message.offset
            if last_offset is not None and tp in self._assigned:
                # PG 事务已提交，才前进位点；分区连续处理，commit 到 last+1。
                await self._commit(consumer, tp, last_offset + 1)
                stats["committed"] += 1
            if failed_at is not None:
                paused.append((tp, failed_at))
            # 其他分区继续处理：getmany 已经推进了所有返回分区的本地 position，
            # 早退会把这些批次整批丢掉（它们既没处理也没提交）。
        for tp, offset in paused:
            await self._rewind(tp, offset)
        return stats

    async def _ensure_positions(self, consumer: Any) -> int:
        """没有已提交位点的分区从最早开始（`auto_offset_reset='none'` 否则直接报错）。"""
        try:
            assigned = set(consumer.assignment())
        except Exception:  # noqa: BLE001 - fake/未就绪
            assigned = set(self._assigned)
        self._assigned.update(assigned)
        started = 0
        for tp in assigned:
            try:
                if await consumer.committed(tp) is None:
                    await consumer.seek_to_beginning(tp)
                    started += 1
            except Exception:  # noqa: BLE001 - 重平衡中该分区可能已不归本实例
                logger.warning("offset init skipped for %s", tp, exc_info=True)
        if started:
            logger.info("initialized offsets from beginning for %s partition(s)", started)
        return started

    async def _commit(self, consumer: Any, tp: Any, offset: int) -> None:
        payload = {tp: OffsetAndMetadata(offset, "")} if OffsetAndMetadata else {tp: offset}
        try:
            await consumer.commit(payload)
            telemetry.inc("kafka_offset_commits_total", group=self._group_id)
        except Exception:  # noqa: BLE001 - 重平衡后位点归属可能已变，重放由幂等兜底
            logger.warning("offset commit failed for %s@%s", tp, offset, exc_info=True)

    async def _rewind(self, tp: Any, offset: int) -> None:
        assert self._consumer is not None
        try:
            # aiokafka 0.12 的 seek() 是同步方法；兼容可等待实现。
            moved = self._consumer.seek(tp, offset)
            if inspect.isawaitable(moved):
                await moved
        except Exception:  # noqa: BLE001
            logger.warning("seek back to %s@%s failed", tp, offset, exc_info=True)

    async def run(self, stop: asyncio.Event, poll_seconds: float | None = None) -> None:
        interval = max(0.05, float(poll_seconds or settings.kafka_consumer_poll_seconds))
        await self.start()
        backoff = 0
        try:
            while not stop.is_set():
                stats = await self.poll_once()
                if stats["paused"]:
                    backoff = min(backoff + 1, 6)
                else:
                    backoff = 0
                if stats["messages"] and not stats["paused"]:
                    continue
                delay = interval if not stats["paused"] else min(2 ** (backoff - 1), 30)
                try:
                    await asyncio.wait_for(stop.wait(), timeout=max(0.05, delay))
                except TimeoutError:
                    pass
        finally:
            await self.stop()

    # ---- 单条处理 -------------------------------------------------------
    def _source(self, message: Any) -> tuple[str, int, int]:
        topic = getattr(message, "topic", None) or self._topic
        partition = getattr(message, "partition", 0) or 0
        return str(topic), int(partition), int(message.offset)

    async def _handle(self, message: Any) -> str:
        if self._handler_delay:
            # 让「正在处理」的窗口足够长，故障注入测试才能稳定命中（默认无延迟）。
            await asyncio.sleep(self._handler_delay)
        raw: bytes = message.value or b""
        try:
            envelope = decode_envelope(raw)
        except PayloadError as exc:
            # 合约校验失败：只保存元数据，不把原始 bytes/文本带进死信。
            await self._dead_letter(
                message, category="contract", error_class=type(exc).__name__,
                envelope=None, raw=raw, attempts=1)
            return "dead"

        for attempt in range(1, self._max_attempts + 1):
            try:
                return await self._process(envelope, raw)
            except PayloadConflict:
                # 内容冲突：保存规范化信封，供修复后定向重放（正文由本系统生成过）。
                await self._dead_letter(
                    message, category="conflict", error_class="PayloadConflict",
                    envelope=envelope, raw=raw, attempts=attempt)
                return "dead"
            except Exception as exc:  # noqa: BLE001
                if _is_store_unavailable(exc):
                    # 不推进位点，交给 run 循环退避后重放；绝不进死信。
                    raise
                if attempt >= self._max_attempts:
                    logger.exception("giving up on event %s", envelope["event_id"])
                    await self._dead_letter(
                        message, category="retry_exhausted",
                        error_class=type(exc).__name__, envelope=envelope, raw=raw,
                        attempts=attempt)
                    return "dead"
                await asyncio.sleep(_backoff_seconds(attempt))
        raise AssertionError("unreachable")

    async def _process(self, envelope: dict[str, Any], raw: bytes) -> str:
        digest = content_hash(envelope)
        async with self._session_factory() as session:
            fresh = (
                await session.execute(
                    _INSERT_PROCESSED,
                    {
                        "consumer": self._group_id,
                        "event_id": envelope["event_id"],
                        "version": int(envelope["schema_version"]),
                        "hash": digest,
                    },
                )
            ).first()
            if fresh is None:
                existing = (
                    await session.execute(
                        _SELECT_HASH,
                        {"consumer": self._group_id, "event_id": envelope["event_id"]},
                    )
                ).first()
                if existing is not None and str(existing[0]) != digest:
                    await session.rollback()
                    raise PayloadConflict("same event_id with different content")
                # 重复消息：不重放业务更新，直接确认。
                await session.commit()
                return "duplicate"
            # 收件记录与投影同一事务：投影失败则整条回滚，位点不前进。
            await self._handler(session, envelope)
            await session.commit()
            return "applied"

    async def _dead_letter(
        self,
        message: Any,
        *,
        category: str,
        error_class: str,
        envelope: dict[str, Any] | None,
        raw: bytes,
        attempts: int,
    ) -> None:
        """先写 DLQ 拿到 ACK，再落台账；两者都成功才允许调用方提交 offset。

        DLQ 不可用时 publish 抛错 → poll_once 退回该条并暂停分区，绝不跳过消息。
        """
        source_topic, source_partition, source_offset = self._source(message)
        failure = build_failure(
            consumer_id=self._group_id,
            source_topic=source_topic,
            source_partition=source_partition,
            source_offset=source_offset,
            category=category,
            error_class=error_class,
            attempts=attempts,
            record=raw,
            envelope=envelope,
        )
        await self._publisher.publish(failure)

        payload = json.dumps(
            {
                "failure_id": failure["failure_id"],
                "error_category": failure["error_category"],
                "error_class": failure["error_class"],
                "error_detail": failure["error_detail"],
                "attempts": failure["attempts"],
                "record_bytes": failure["record_bytes"],
                "record_sha256": failure["record_sha256"],
            },
            sort_keys=True,
        )
        async with self._session_factory() as session:
            await session.execute(
                _DEAD_LETTER,
                {
                    "consumer": self._group_id,
                    "event_id": failure["event_id"],
                    "failure_id": failure["failure_id"],
                    "source_topic": source_topic,
                    "source_partition": source_partition,
                    "source_offset": source_offset,
                    "reason": error_class,
                    "payload": payload,
                },
            )
            await session.commit()


def _session_factory(url: str) -> tuple[Any, async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(url, pool_pre_ping=True)
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    return engine, factory


def build(group: str) -> tuple[EventConsumer, Any]:
    if group == "stats":
        url = settings.kafka_stats_database_url or settings.database_url
        handler, group_id = apply_ticket_stats, settings.kafka_stats_group_id
    elif group == "activity":
        url = settings.kafka_activity_database_url or settings.database_url
        handler, group_id = apply_ticket_activity, settings.kafka_activity_group_id
    else:  # pragma: no cover - argparse 已限制
        raise SystemExit(f"unknown consumer group: {group}")
    engine, factory = _session_factory(url)
    consumer = EventConsumer(
        group_id=group_id, group_key=group, handler=handler, session_factory=factory)
    return consumer, engine


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Kafka ticket-event consumer")
    parser.add_argument("--group", choices=["stats", "activity"], required=True)
    parser.add_argument("--once", action="store_true", help="drain until idle, then exit")
    parser.add_argument("--idle-seconds", type=float, default=2.0)
    parser.add_argument("--interval", type=float, default=settings.kafka_consumer_poll_seconds)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    consumer, engine = build(args.group)
    telemetry.start_http(settings.kafka_metrics_port)

    async def run() -> int:
        try:
            if args.once:
                await consumer.start()
                totals = {"messages": 0, "applied": 0, "duplicate": 0, "dead": 0,
                          "committed": 0, "paused": 0}
                idle = 0.0
                while idle < args.idle_seconds:
                    stats = await consumer.poll_once()
                    if stats["messages"]:
                        idle = 0.0
                    else:
                        idle += max(0.2, args.interval)
                    for key, value in stats.items():
                        totals[key] += value
                print(json.dumps(totals, ensure_ascii=False), flush=True)
                return 0
            stop = asyncio.Event()
            loop = asyncio.get_running_loop()

            def _stop(*_args: object) -> None:
                stop.set()

            for sig in (signal.SIGTERM, signal.SIGINT):
                try:
                    loop.add_signal_handler(sig, _stop)
                except (NotImplementedError, RuntimeError):
                    signal.signal(sig, _stop)
            await consumer.run(stop, args.interval)
            return 0
        finally:
            await consumer.stop()
            await engine.dispose()

    return asyncio.run(run())


if __name__ == "__main__":
    sys.exit(main())
