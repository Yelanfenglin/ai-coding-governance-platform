"""K0 冒烟：宿主 EXTERNAL listener + aiokafka 连接/发布/消费/重平衡/NoOffset 行为。

前置：`infra/kafka/compose.yaml` 实验栈已启动，宿主可访问 127.0.0.1:19092。
依赖：aiokafka==0.12.0（见 infra/kafka/requirements.txt）。

用法：
  python scripts/verify_kafka_k0.py --bootstrap 127.0.0.1:19092
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
import uuid

from aiokafka import AIOKafkaConsumer, AIOKafkaProducer
from aiokafka.admin import AIOKafkaAdminClient, NewTopic
from aiokafka.errors import NoOffsetForPartitionError, TopicAlreadyExistsError

TOPIC = "lab.k0.smoke.v1"
PARTITIONS = 6
MESSAGES = 12


async def ensure_topic(bootstrap: str) -> None:
    admin = AIOKafkaAdminClient(bootstrap_servers=bootstrap, client_id="k0-admin")
    await admin.start()
    try:
        await admin.create_topics(
            [NewTopic(name=TOPIC, num_partitions=PARTITIONS, replication_factor=1)]
        )
    except TopicAlreadyExistsError:
        pass
    finally:
        await admin.close()


async def produce(bootstrap: str, start: int, count: int) -> int:
    producer = AIOKafkaProducer(
        bootstrap_servers=bootstrap, acks="all", enable_idempotence=True,
        client_id="k0-producer",
    )
    await producer.start()
    try:
        for i in range(start, start + count):
            key = f"team-{i % 2}:ticket-{i % 6}".encode()
            await producer.send_and_wait(
                TOPIC, json.dumps({"seq": i}).encode(), key=key
            )
    finally:
        await producer.stop()
    return count


async def consume_once(bootstrap: str, group: str, expected: int) -> tuple[int, set[int]]:
    consumer = AIOKafkaConsumer(
        TOPIC, bootstrap_servers=bootstrap, group_id=group,
        auto_offset_reset="earliest", enable_auto_commit=False,
        client_id="k0-consumer",
    )
    await consumer.start()
    seen = 0
    partitions: set[int] = set()
    deadline = time.monotonic() + 20
    try:
        while seen < expected and time.monotonic() < deadline:
            batch = await consumer.getmany(timeout_ms=1000)
            for tp, messages in batch.items():
                for _ in messages:
                    seen += 1
                    partitions.add(tp.partition)
                if messages:
                    await consumer.commit({tp: messages[-1].offset + 1})
    finally:
        await consumer.stop()
    return seen, partitions


async def no_offset_behaviour(bootstrap: str) -> str:
    """auto_offset_reset='none' 且新组无位点时，实测首次 poll 的行为。"""
    consumer = AIOKafkaConsumer(
        TOPIC, bootstrap_servers=bootstrap, group_id=f"k0-none-{uuid.uuid4().hex[:8]}",
        auto_offset_reset="none", enable_auto_commit=False, client_id="k0-none",
    )
    await consumer.start()
    try:
        await consumer.getmany(timeout_ms=1500)
        return "no-error"
    except NoOffsetForPartitionError:
        return "NoOffsetForPartitionError"
    except Exception as exc:  # noqa: BLE001 - 记录真实异常类型
        return type(exc).__name__
    finally:
        await consumer.stop()


async def rebalance(bootstrap: str, duration: float = 8.0) -> dict[str, object]:
    group = f"k0-rebalance-{uuid.uuid4().hex[:8]}"
    counts = {"c1": 0, "c2": 0}
    stop = asyncio.Event()
    consumers: dict[str, AIOKafkaConsumer] = {}

    async def run(name: str) -> None:
        consumer = AIOKafkaConsumer(
            TOPIC, bootstrap_servers=bootstrap, group_id=group,
            auto_offset_reset="earliest", enable_auto_commit=True,
            client_id=f"k0-{name}",
        )
        consumers[name] = consumer
        await consumer.start()
        try:
            while not stop.is_set():
                batch = await consumer.getmany(timeout_ms=300)
                for _tp, messages in batch.items():
                    counts[name] += len(messages)
        finally:
            await consumer.stop()

    first = asyncio.create_task(run("c1"))
    await asyncio.sleep(2.0)
    await produce(bootstrap, 100, MESSAGES)
    await asyncio.sleep(2.0)
    second = asyncio.create_task(run("c2"))
    await asyncio.sleep(2.0)
    await produce(bootstrap, 200, MESSAGES)
    await asyncio.sleep(duration)
    assignments = {
        name: {tp.partition for tp in consumer.assignment()}
        for name, consumer in consumers.items()
    }
    stop.set()
    await asyncio.gather(first, second, return_exceptions=True)
    return {"counts": counts, "assignments": assignments}


async def main_async() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--bootstrap", default="127.0.0.1:19092")
    args = parser.parse_args()
    checks: list[tuple[str, bool, str]] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        checks.append((name, ok, detail))
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {detail}" if detail and not ok else ""))

    await ensure_topic(args.bootstrap)
    sent = await produce(args.bootstrap, 0, MESSAGES)
    seen, partitions = await consume_once(
        args.bootstrap, f"k0-once-{uuid.uuid4().hex[:8]}", sent)
    check("host EXTERNAL produce/consume", seen == sent, f"sent={sent} seen={seen}")
    check("partition distribution", len(partitions) > 1, f"partitions={sorted(partitions)}")

    behaviour = await no_offset_behaviour(args.bootstrap)
    check("auto_offset_reset='none' new group",
          behaviour == "NoOffsetForPartitionError", behaviour)

    result = await rebalance(args.bootstrap)
    a1 = result["assignments"]["c1"]  # type: ignore[index]
    a2 = result["assignments"]["c2"]  # type: ignore[index]
    disjoint = a1.isdisjoint(a2)
    covered = len(a1 | a2) == PARTITIONS
    both_active = result["counts"]["c1"] > 0 and result["counts"]["c2"] > 0  # type: ignore[index]
    check("rebalance partitions disjoint & complete", disjoint and covered,
          f"c1={sorted(a1)} c2={sorted(a2)}")
    check("rebalance both consumers active", both_active, str(result["counts"]))

    passed = sum(1 for _, ok, _ in checks if ok)
    print(f"\nK0 smoke: {passed}/{len(checks)} checks passed")
    print(json.dumps({"checks": checks}, ensure_ascii=False))
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    raise SystemExit(asyncio.run(main_async()))
