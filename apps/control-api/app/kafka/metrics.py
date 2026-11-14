"""K5 运行指标：Outbox 年龄、两组消费 lag、DLQ 进入量、投影对账。

这是**运维侧**工具，不挂到公共 API 上：它需要读 `outbox_events`、
`processed_events` 和死信台账，超出最小权限 API 角色的只读范围，因此在容器里以
运维账号运行（`python -m app.kafka.metrics --json`），供看板/巡检脚本消费。

lag 口径（计划 §8）：Broker 的 log-end offset − 该组已提交 offset，**不用**进程里
「已拉到哪」冒充；没有已提交位点时按 log-start 计算，也就是「整段积压」。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from ..settings import settings
from .dlq import dlq_topic, replay_topic

logger = logging.getLogger("kafka.metrics")

_OUTBOX_COUNTS = text(
    """
select state, count(*) from control.outbox_events
where destination = :dest
group by state
"""
)

_OUTBOX_AGE = text(
    """
select coalesce(extract(epoch from now() - min(created_at)), 0)
from control.outbox_events
where destination = :dest and state in ('pending', 'processing')
"""
)

_PROCESSED = text(
    """
select consumer_id, count(*) from control.processed_events group by consumer_id
"""
)

_DEAD_LETTERS = text(
    """
select consumer_id, count(*),
       count(*) filter (where payload->>'error_category' = 'contract'),
       count(*) filter (where payload->>'error_category' = 'conflict'),
       count(*) filter (where payload->>'error_category' = 'retry_exhausted')
from control_lab.consumer_dead_letters
group by consumer_id
"""
)

_PROJECTIONS = text(
    """
select (select coalesce(sum(event_count), 0) from control_lab.ticket_event_stats),
       (select count(*) from control_lab.ticket_activity)
"""
)

#: 对账必须取「源事件 / 统计投影 / 活动投影」的**团队并集**：只从源表左连接会漏掉
#: 「源事件已清理但投影还在」的团队，从而把不一致报成一致。
_RECONCILE = text(
    """
with source as (
  select d.team_id, count(*) as events
  from control.domain_events d
  join control.outbox_events o
    on o.event_id = d.event_id and o.team_id = d.team_id
  where o.destination = :dest
  group by d.team_id
), stats as (
  select team_id, coalesce(sum(event_count), 0) as counted
  from control_lab.ticket_event_stats group by team_id
), activity as (
  select team_id, count(*) as rows from control_lab.ticket_activity group by team_id
), teams as (
  select team_id from source
  union select team_id from stats
  union select team_id from activity
)
select t.team_id, coalesce(s.events, 0), coalesce(st.counted, 0), coalesce(a.rows, 0)
from teams t
left join source s on s.team_id = t.team_id
left join stats st on st.team_id = t.team_id
left join activity a on a.team_id = t.team_id
order by t.team_id
"""
)


def _stamp(value: object) -> str:
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


async def _db_metrics(factory: async_sessionmaker[AsyncSession], destination: str) -> dict[str, Any]:
    async with factory() as session:
        counts = {
            row[0]: int(row[1])
            for row in (await session.execute(_OUTBOX_COUNTS, {"dest": destination})).all()
        }
        age = float(
            (await session.execute(_OUTBOX_AGE, {"dest": destination})).scalar() or 0)
        processed = {
            row[0]: int(row[1]) for row in (await session.execute(_PROCESSED)).all()
        }
        dead_rows = (await session.execute(_DEAD_LETTERS)).all()
        stats_total, activity_rows = (await session.execute(_PROJECTIONS)).first() or (0, 0)
        reconcile_rows = (await session.execute(_RECONCILE, {"dest": destination})).all()

    dead_letters = {
        row[0]: {
            "total": int(row[1]),
            "contract": int(row[2]),
            "conflict": int(row[3]),
            "retry_exhausted": int(row[4]),
        }
        for row in dead_rows
    }
    teams = []
    for row in reconcile_rows:
        expected = int(row[1])
        stats_ok = int(row[2]) == expected
        activity_ok = int(row[3]) == expected
        teams.append({
            "team_id": str(row[0]),
            "source_events": expected,
            "stats_count": int(row[2]),
            "activity_rows": int(row[3]),
            "consistent": stats_ok and activity_ok,
        })
    return {
        "outbox": {
            "counts": counts,
            "oldest_unfinished_age_seconds": round(age, 3),
            "backlog": counts.get("pending", 0) + counts.get("processing", 0),
        },
        "processed_events": processed,
        "dead_letters": dead_letters,
        "projections": {
            "stats_total": int(stats_total),
            "activity_rows": int(activity_rows),
        },
        "reconciliation": {
            "teams": len(teams),
            "mismatched": [t for t in teams if not t["consistent"]],
            "consistent": all(t["consistent"] for t in teams),
        },
    }


async def _group_lag(group_id: str, topics: list[str], bootstrap: str) -> dict[str, Any]:
    """log-end − committed；无已提交位点则按 log-start 计。"""
    from aiokafka import AIOKafkaConsumer, TopicPartition
    from aiokafka.admin import AIOKafkaAdminClient

    admin = AIOKafkaAdminClient(bootstrap_servers=bootstrap)
    consumer = AIOKafkaConsumer(
        bootstrap_servers=bootstrap,
        # 真实 group：group_id=None 时 aiokafka 的 NoGroup 协调器在 stop() 会抛错。
        group_id=f"metrics-{uuid.uuid4().hex[:8]}",
        enable_auto_commit=False,
        client_id="kafka-metrics",
    )
    await admin.start()
    await consumer.start()
    try:
        described = await admin.describe_topics(topics)
        tps = [
            TopicPartition(topic["topic"], partition["partition"])
            for topic in described
            for partition in topic.get("partitions", [])
        ]
        if not tps:
            return {"group_id": group_id, "total": 0, "by_partition": []}
        assigned = consumer.assign(tps)
        if hasattr(assigned, "__await__"):  # pragma: no cover - 兼容可等待实现
            await assigned
        begins = await consumer.beginning_offsets(tps)
        ends = await consumer.end_offsets(tps)
        committed = await admin.list_consumer_group_offsets(group_id)
        by_partition = []
        total = 0
        for tp in tps:
            meta = committed.get(tp)
            position = int(meta.offset) if meta is not None else int(begins.get(tp, 0))
            lag = max(0, int(ends.get(tp, 0)) - position)
            total += lag
            by_partition.append({
                "topic": tp.topic,
                "partition": tp.partition,
                "committed": None if meta is None else int(meta.offset),
                "log_end": int(ends.get(tp, 0)),
                "lag": lag,
            })
        return {"group_id": group_id, "total": total, "by_partition": by_partition}
    finally:
        # aiokafka 0.12：consumer 用 stop()，Admin 用 close()（没有 stop）。
        try:
            await consumer.stop()
        except BaseException:  # noqa: BLE001 - 清理阶段不影响结果
            logger.warning("metrics consumer stop failed", exc_info=True)
        try:
            await admin.close()
        except BaseException:  # noqa: BLE001
            logger.warning("metrics admin close failed", exc_info=True)


def _group_specs() -> list[dict[str, Any]]:
    return [
        {
            "group_id": settings.kafka_stats_group_id,
            "topics": [settings.kafka_topic, replay_topic("stats")],
            "dead_letter_topic": dlq_topic("stats"),
        },
        {
            "group_id": settings.kafka_activity_group_id,
            "topics": [settings.kafka_topic, replay_topic("activity")],
            "dead_letter_topic": dlq_topic("activity"),
        },
    ]


async def collect(*, with_kafka: bool = True) -> dict[str, Any]:
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    try:
        report = await _db_metrics(factory, settings.kafka_destination)
    finally:
        await engine.dispose()

    report["generated_at"] = _stamp(datetime.now(UTC))
    report["destination"] = settings.kafka_destination
    report["consumers"] = []
    if with_kafka:
        for spec in _group_specs():
            lag = await _group_lag(
                spec["group_id"], spec["topics"], settings.kafka_bootstrap_servers)
            lag["dead_letter_topic"] = spec["dead_letter_topic"]
            lag["processed_events"] = report["processed_events"].get(spec["group_id"], 0)
            lag["dead_letters"] = report["dead_letters"].get(spec["group_id"], {}).get("total", 0)
            report["consumers"].append(lag)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Kafka pipeline metrics (operator tool)")
    parser.add_argument("--no-kafka", action="store_true",
                        help="skip broker round-trips (DB counters only)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")
    report = asyncio.run(collect(with_kafka=not args.no_kafka))
    print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
