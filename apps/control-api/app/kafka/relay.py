"""Kafka Outbox Relay（K2）。

语义（与计划 §5.2 一致）：

- 短事务认领：`FOR UPDATE SKIP LOCKED` 取一条 pending（到期）或 processing（租约过期）
  的 Outbox 行，写新的 `claim_token` / `locked_until` / `attempts`，立即提交；
- 数据库锁释放后才发送 Kafka；发送的是 `domain_events.payload` 里**已保存的完整信封**，
  不重新生成 event_id / occurred_at / 正文；
- 收到 Broker ACK 后，另一个短事务只更新 `id + claim_token + state='processing'` 匹配的行；
- 旧 claim_token 晚到不能覆盖新认领者的状态；
- 发送失败按有界指数退避回到 pending；合约/序列化错误标 dead；
- 发送超时（未知是否已送达）停止并重建 Producer，按「允许重复」处理。

交付语义是至少一次；重复消息由消费者按 event_id 去重（K3）。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import signal
import sys
import time
from typing import Any
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from ..settings import settings
from . import telemetry
from .contracts import canonical_json

logger = logging.getLogger("kafka.relay")

_CLAIM_SQL = text(
    """
with candidate as (
    select o.id
    from control.outbox_events o
    where o.destination = :dest
      and (
        (o.state = 'pending' and o.next_attempt_at <= now())
        or (o.state = 'processing' and o.locked_until < now())
      )
    order by o.id
    limit 1
    for update of o skip locked
), claimed as (
    update control.outbox_events o
    set state = 'processing',
        claim_token = :token,
        locked_by = :worker,
        locked_until = now() + make_interval(secs => :lease),
        attempts = o.attempts + 1,
        updated_at = now()
    from candidate c
    where o.id = c.id
    returning o.id, o.team_id, o.event_id, o.claim_token, o.attempts
)
select c.id, c.team_id, c.event_id, c.claim_token, c.attempts, d.payload
from claimed c
join control.domain_events d
  on d.event_id = c.event_id and d.team_id = c.team_id
"""
)

_MARK_DONE = text(
    """
update control.outbox_events
set state = 'done', locked_by = null, locked_until = null,
    last_error = null, updated_at = now()
where id = :id and claim_token = :token and state = 'processing'
returning id
"""
)

_MARK_RETRY = text(
    """
update control.outbox_events
set state = 'pending', locked_by = null, locked_until = null,
    next_attempt_at = now() + make_interval(secs => :backoff),
    last_error = :error, updated_at = now()
where id = :id and claim_token = :token and state = 'processing'
returning id
"""
)

_MARK_DEAD = text(
    """
update control.outbox_events
set state = 'dead', locked_by = null, locked_until = null,
    last_error = :error, updated_at = now()
where id = :id and claim_token = :token and state = 'processing'
returning id
"""
)


def backoff_seconds(attempts: int) -> int:
    """1,2,4,8,... 封顶 max_backoff；attempts 从 1 开始（认领时 +1）。"""
    cap = max(1, int(settings.kafka_relay_max_backoff_seconds))
    return min(2 ** max(0, int(attempts) - 1), cap)


def _envelope_from(payload: object) -> dict[str, Any]:
    if isinstance(payload, str):
        payload = json.loads(payload)
    if not isinstance(payload, dict):
        raise ValueError("stored payload is not an object")
    for field in ("event_id", "team_id", "aggregate_id", "event_type"):
        if not payload.get(field):
            raise ValueError(f"stored payload missing {field}")
    return payload


async def claim_one(
    session: AsyncSession,
    *,
    destination: str | None = None,
    worker_id: str | None = None,
    lease_seconds: int | None = None,
) -> dict[str, Any] | None:
    token = str(uuid4())
    row = (
        await session.execute(
            _CLAIM_SQL,
            {
                "dest": destination or settings.kafka_destination,
                "worker": worker_id or settings.kafka_relay_worker_id,
                "token": token,
                "lease": int(lease_seconds or settings.kafka_relay_claim_lease_seconds),
            },
        )
    ).first()
    await session.commit()
    if row is None:
        return None
    return {
        "id": int(row[0]),
        "team_id": str(row[1]),
        "event_id": str(row[2]),
        "claim_token": str(row[3]),
        "attempts": int(row[4]),
        "payload": row[5],
    }


async def mark_done(session: AsyncSession, *, outbox_id: int, claim_token: str) -> bool:
    row = (
        await session.execute(_MARK_DONE, {"id": outbox_id, "token": claim_token})
    ).first()
    await session.commit()
    return row is not None


async def mark_retry(
    session: AsyncSession, *, outbox_id: int, claim_token: str, error: str, backoff: int
) -> bool:
    row = (
        await session.execute(
            _MARK_RETRY,
            {"id": outbox_id, "token": claim_token, "error": error, "backoff": int(backoff)},
        )
    ).first()
    await session.commit()
    return row is not None


async def mark_dead(
    session: AsyncSession, *, outbox_id: int, claim_token: str, error: str
) -> bool:
    row = (
        await session.execute(
            _MARK_DEAD, {"id": outbox_id, "token": claim_token, "error": error}
        )
    ).first()
    await session.commit()
    return row is not None


def _default_producer() -> Any:
    from aiokafka import AIOKafkaProducer

    return AIOKafkaProducer(
        bootstrap_servers=settings.kafka_bootstrap_servers,
        acks="all",
        enable_idempotence=True,
        client_id=settings.kafka_relay_worker_id,
    )


async def _bounded_stop(producer: Any) -> None:
    """关闭 Producer 必须有时间边界。

    Broker 不可达时 aiokafka 的 `stop()` 要等发送任务与在途批次收尾，可能长时间不返回；
    若在重试路径上直接 `await`，Outbox 行会一直停在 `processing`，直到租约过期才被回收。
    这里给一个上限，超时就丢弃实例（引用已摘除），让后续认领用新 Producer。
    """
    timeout = max(0.5, float(settings.kafka_relay_producer_stop_timeout_seconds))
    try:
        await asyncio.wait_for(producer.stop(), timeout=timeout)
    except TimeoutError:
        logger.warning("producer.stop() exceeded %.1fs; abandoning instance", timeout)
    except Exception:  # noqa: BLE001 - 关闭失败不影响主流程
        logger.warning("producer.stop() failed; abandoning instance", exc_info=True)


class Relay:
    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        producer_factory: Any | None = None,
        worker_id: str | None = None,
        destination: str | None = None,
        topic: str | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._producer_factory = producer_factory or _default_producer
        self._worker_id = worker_id or settings.kafka_relay_worker_id
        self._destination = destination or settings.kafka_destination
        self._topic = topic or settings.kafka_topic
        self._producer: Any | None = None
        for result in ("ok", "retry", "dead"):
            telemetry.seed("kafka_relay_publish_total", result=result)

    async def _ensure_producer(self) -> Any:
        if self._producer is not None:
            return self._producer
        # 先 start 成功再缓存：start 失败（Broker 不可达）时若提前缓存，后续每次都会
        # 复用一个从未启动的实例，白白等到发送超时。
        producer = self._producer_factory()
        try:
            await asyncio.wait_for(
                producer.start(),
                timeout=settings.kafka_relay_producer_start_timeout_seconds,
            )
        except BaseException:
            await _bounded_stop(producer)
            raise
        self._producer = producer
        return self._producer

    async def _reset_producer(self) -> None:
        # 先摘引用再停：即使 stop 超时/抛错，也不会继续复用这个实例。
        producer, self._producer = self._producer, None
        if producer is not None:
            await _bounded_stop(producer)

    async def close(self) -> None:
        await self._reset_producer()

    async def run_once(self) -> dict[str, Any]:
        async with self._session_factory() as session:
            claimed = await claim_one(
                session, destination=self._destination, worker_id=self._worker_id
            )
        if claimed is None:
            return {"claimed": False}

        try:
            envelope = _envelope_from(claimed["payload"])
            if str(envelope["event_id"]) != claimed["event_id"]:
                raise ValueError("envelope event_id does not match outbox event_id")
            key = f"{envelope['team_id']}:{envelope['aggregate_id']}".encode()
            value = canonical_json(envelope).encode("utf-8")
            producer = await self._ensure_producer()
            send_started = time.perf_counter()
            await asyncio.wait_for(
                producer.send_and_wait(self._topic, value=value, key=key),
                timeout=settings.kafka_relay_send_timeout_seconds,
            )
            telemetry.observe(
                "kafka_relay_publish_seconds", time.perf_counter() - send_started,
                result="ok")
        except (ValueError, KeyError, TypeError) as exc:
            telemetry.inc("kafka_relay_publish_total", result="dead")
            await self._mark("dead", claimed, error=type(exc).__name__)
            return {"claimed": True, "dead": True, "id": claimed["id"],
                    "error": type(exc).__name__}
        except Exception as exc:  # noqa: BLE001 - 发送失败按可重试处理
            if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
                # 超时后 Broker 可能已接收：重建 Producer，事件按未知处理，允许重复。
                await self._reset_producer()
            backoff = backoff_seconds(claimed["attempts"])
            telemetry.inc("kafka_relay_publish_total", result="retry")
            await self._mark("retry", claimed, error=type(exc).__name__, backoff=backoff)
            return {"claimed": True, "retried": True, "id": claimed["id"],
                    "attempts": claimed["attempts"], "backoff": backoff,
                    "error": type(exc).__name__}

        telemetry.inc("kafka_relay_publish_total", result="ok")
        await self._mark("done", claimed)
        return {"claimed": True, "sent": True, "id": claimed["id"],
                "event_id": claimed["event_id"]}

    async def _mark(
        self, kind: str, claimed: dict[str, Any], *, error: str | None = None,
        backoff: int | None = None,
    ) -> None:
        async with self._session_factory() as session:
            if kind == "done":
                ok = await mark_done(
                    session, outbox_id=claimed["id"], claim_token=claimed["claim_token"])
            elif kind == "retry":
                ok = await mark_retry(
                    session, outbox_id=claimed["id"], claim_token=claimed["claim_token"],
                    error=error or "unknown", backoff=backoff or 1)
            else:
                ok = await mark_dead(
                    session, outbox_id=claimed["id"], claim_token=claimed["claim_token"],
                    error=error or "unknown")
        if not ok:
            # 租约过期后被别的 Relay 重新认领：旧认领者晚到，不能覆盖。
            logger.warning("stale claim token for outbox %s (%s)", claimed["id"], kind)


async def run_loop(relay: Relay, stop: asyncio.Event, poll_seconds: float) -> None:
    while not stop.is_set():
        result = await relay.run_once()
        if not result.get("claimed"):
            try:
                await asyncio.wait_for(stop.wait(), timeout=max(0.05, poll_seconds))
            except TimeoutError:
                pass


def _session_factory() -> tuple[Any, async_sessionmaker[AsyncSession]]:
    # 优先用独立的 relay 账号（只有 outbox_events/domain_events 的权限），避免超级用户。
    engine = create_async_engine(
        settings.kafka_relay_database_url or settings.database_url, pool_pre_ping=True
    )
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    return engine, factory


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Kafka outbox relay")
    parser.add_argument("--once", action="store_true", help="claim and publish one row, then exit")
    parser.add_argument("--interval", type=float, default=settings.kafka_relay_poll_seconds)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    engine, factory = _session_factory()
    relay = Relay(session_factory=factory)
    telemetry.start_http(settings.kafka_metrics_port)

    async def run() -> int:
        try:
            if args.once:
                print(json.dumps(await relay.run_once(), ensure_ascii=False), flush=True)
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
            await run_loop(relay, stop, args.interval)
            return 0
        finally:
            await relay.close()
            await engine.dispose()

    return asyncio.run(run())


if __name__ == "__main__":
    sys.exit(main())
