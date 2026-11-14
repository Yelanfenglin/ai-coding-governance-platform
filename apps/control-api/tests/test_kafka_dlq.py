"""K4 DLQ：稳定 failure_id、正文边界、发布器启停边界（纯 fake）。"""

from __future__ import annotations

import asyncio
import json
from uuid import uuid4

import pytest

import app.kafka.dlq as dlq_module
from app.kafka.contracts import build_envelope, content_hash
from app.kafka.dlq import DlqPublisher, build_failure, dlq_topic, failure_id_for, replay_topic


class _Producer:
    def __init__(self, fail_start: BaseException | None = None,
                 fail_send: BaseException | None = None) -> None:
        self.fail_start = fail_start
        self.fail_send = fail_send
        self.started = False
        self.stopped = False
        self.sent: list[tuple[str, bytes, bytes]] = []

    async def start(self) -> None:
        if self.fail_start is not None:
            raise self.fail_start
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    async def send_and_wait(self, topic, value=None, key=None, headers=None):
        if self.fail_send is not None:
            raise self.fail_send
        self.sent.append((topic, value, key))


def _envelope():
    return build_envelope(
        team_id=uuid4(), ticket_id=uuid4(), ticket_sequence=2,
        event_type="ticket.created", payload={},
    )


def test_topic_naming_derives_from_main_topic() -> None:
    assert dlq_topic("stats") == "lab.ticket-events.stats.dlq.v1"
    assert replay_topic("activity") == "lab.ticket-events.activity.replay.v1"
    assert dlq_topic("stats", "other.events.v1") == "other.events.stats.dlq.v1"


def test_failure_id_is_stable_and_position_sensitive() -> None:
    first = failure_id_for(consumer_id="c1", source_topic="t", source_partition=1, source_offset=10)
    again = failure_id_for(consumer_id="c1", source_topic="t", source_partition=1, source_offset=10)
    other_offset = failure_id_for(
        consumer_id="c1", source_topic="t", source_partition=1, source_offset=11)
    other_group = failure_id_for(
        consumer_id="c2", source_topic="t", source_partition=1, source_offset=10)
    assert first == again
    assert first != other_offset and first != other_group


def test_contract_failure_keeps_metadata_only() -> None:
    raw = b'{"prompt": "secret text", "oops": true}'
    failure = build_failure(
        consumer_id="lab-ticket-stats-v1", source_topic="lab.ticket-events.v1",
        source_partition=2, source_offset=9, category="contract",
        error_class="PayloadError", attempts=1, record=raw, envelope=None)
    assert failure["event_id"] is None
    assert failure["record_bytes"] == len(raw)
    assert failure["record_sha256"]
    assert "envelope" not in failure
    # 原始正文与异常文本都不得出现
    body = json.dumps(failure, ensure_ascii=False)
    assert "secret text" not in body
    assert failure["error_detail"] == "payload failed the integration contract"


def test_conflict_failure_carries_envelope_and_hash() -> None:
    envelope = _envelope()
    failure = build_failure(
        consumer_id="lab-ticket-stats-v1", source_topic="lab.ticket-events.v1",
        source_partition=0, source_offset=1, category="conflict",
        error_class="PayloadConflict", attempts=2, record=b"{}", envelope=envelope)
    assert failure["event_id"] == envelope["event_id"]
    assert failure["envelope"] == envelope
    assert failure["envelope_sha256"] == content_hash(envelope)
    assert failure["error_category"] == "conflict"


def test_unknown_category_is_rejected() -> None:
    with pytest.raises(ValueError):
        build_failure(
            consumer_id="c", source_topic="t", source_partition=0, source_offset=0,
            category="whatever", error_class="X", attempts=1, record=b"", envelope=None)


def test_publisher_publishes_with_failure_id_as_key() -> None:
    producer = _Producer()
    publisher = DlqPublisher(topic="dlq", producer_factory=lambda: producer)
    failure = build_failure(
        consumer_id="c", source_topic="t", source_partition=0, source_offset=5,
        category="contract", error_class="PayloadError", attempts=1, record=b"x",
        envelope=None)
    asyncio.run(publisher.publish(failure))

    topic, value, key = producer.sent[0]
    assert topic == "dlq"
    assert key == failure["failure_id"].encode()
    assert json.loads(value)["failure_id"] == failure["failure_id"]


def test_failed_start_is_not_cached_and_send_failure_resets(monkeypatch) -> None:
    created: list[_Producer] = []

    class _Flaky(_Producer):
        async def start(self) -> None:
            if len(created) == 1:
                raise ConnectionError("dlq broker unreachable")
            await super().start()

    def factory() -> _Flaky:
        producer = _Flaky()
        created.append(producer)
        return producer

    publisher = DlqPublisher(topic="dlq", producer_factory=factory)
    with pytest.raises(ConnectionError):
        asyncio.run(publisher._ensure())
    assert publisher._producer is None

    producer = asyncio.run(publisher._ensure())
    assert producer is created[-1] and producer.started is True

    # 发送超时后不得继续复用（Broker 状态未知），下次 publish 重新 start
    monkeypatch.setattr(dlq_module.settings, "kafka_dlq_send_timeout_seconds", 0.05)

    class _Slow(_Producer):
        async def send_and_wait(self, topic, value=None, key=None, headers=None):
            await asyncio.sleep(5)

    slow = _Slow()
    publisher._producer = slow
    failure = build_failure(
        consumer_id="c", source_topic="t", source_partition=0, source_offset=1,
        category="contract", error_class="PayloadError", attempts=1, record=b"x",
        envelope=None)
    with pytest.raises((TimeoutError, asyncio.TimeoutError)):
        asyncio.run(publisher.publish(failure))
    assert publisher._producer is None
    assert slow.stopped is True
