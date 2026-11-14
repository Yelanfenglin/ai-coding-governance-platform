"""K4 定向重放：去重、筛选、信封校验、dry-run 不发送（纯 fake）。"""

from __future__ import annotations

import asyncio
import json
from uuid import uuid4

import pytest

import app.kafka.replay as replay_module
from app.kafka.contracts import build_envelope, canonical_json, content_hash
from app.kafka.dlq import failure_id_for, record_sha256
from app.kafka.replay import ReplayError, dedupe, envelope_from_failure, run, select


def _envelope(**overrides):
    envelope = build_envelope(
        team_id=uuid4(), ticket_id=uuid4(), ticket_sequence=4,
        event_type="ticket.created", payload={},
    )
    envelope.update(overrides)
    return envelope


def _failure(*, offset: int = 1, envelope: dict | None = None, **extra) -> dict:
    failure = {
        "failure_id": failure_id_for(
            consumer_id="lab-ticket-stats-v1", source_topic="lab.ticket-events.v1",
            source_partition=0, source_offset=offset),
        "failed_consumer": "lab-ticket-stats-v1",
        "source_topic": "lab.ticket-events.v1",
        "source_partition": 0,
        "source_offset": offset,
        "event_id": (envelope or {}).get("event_id"),
        "error_category": "conflict" if envelope else "contract",
        "record_sha256": "abc",
    }
    if envelope is not None:
        failure["envelope"] = envelope
        failure["envelope_sha256"] = content_hash(envelope)
    failure.update(extra)
    return failure


def test_dedupe_keeps_first_per_failure_id() -> None:
    first = _failure(offset=1)
    duplicate = dict(first, error_category="retry_exhausted")
    other = _failure(offset=2)
    kept = dedupe([first, duplicate, other])
    assert kept == [first, other]


def test_select_filters_by_failure_event_source_and_limit() -> None:
    a = _failure(offset=1, envelope=_envelope())
    b = _failure(offset=2, envelope=_envelope())
    c = _failure(offset=3, envelope=_envelope())

    assert select([a, b, c], failure_ids=[b["failure_id"]]) == [b]
    assert select([a, b, c], event_ids=[c["event_id"]]) == [c]
    assert select([a, b, c], source="lab.ticket-events.v1:0:2") == [b]
    assert select([a, b, c], limit=2) == [a, b]
    with pytest.raises(ReplayError):
        select([a], source="bad-source")


def test_envelope_from_failure_rejects_tampered_body() -> None:
    envelope = _envelope()
    failure = _failure(envelope=envelope)
    tampered = json.loads(json.dumps(failure))
    tampered["envelope"]["ticket_sequence"] = 999
    with pytest.raises(ReplayError):
        envelope_from_failure(tampered)


def test_envelope_from_failure_rejects_identity_mismatch() -> None:
    failure = _failure(envelope=_envelope())
    failure["event_id"] = str(uuid4())
    with pytest.raises(ReplayError):
        envelope_from_failure(failure)


def test_dry_run_reports_without_publishing(monkeypatch) -> None:
    failures = [_failure(offset=1, envelope=_envelope()), _failure(offset=2)]
    published: list = []

    async def fake_read(topic: str, *, idle_seconds: float):
        return failures

    async def fake_publish(topic, envelope, failure):  # pragma: no cover - 不应被调用
        published.append(topic)

    monkeypatch.setattr(replay_module, "_read_dlq", fake_read)
    monkeypatch.setattr(replay_module, "_publish", fake_publish)

    result = asyncio.run(run(group="stats", failure_ids=None, event_ids=None,
                             source=None, limit=None, execute=False))
    assert result["executed"] is False
    assert result["selected"] == 2 and result["published"] == 0
    assert result["dlq_topic"] == "lab.ticket-events.stats.dlq.v1"
    assert result["replay_topic"] == "lab.ticket-events.stats.replay.v1"
    assert [item["has_envelope"] for item in result["items"]] == [True, False]
    assert published == []


def test_execute_publishes_envelope_and_rejects_tampered_source(monkeypatch) -> None:
    good_envelope = _envelope()
    bad_source = _envelope()
    bad_record = canonical_json(bad_source).encode()
    failures = [
        _failure(offset=1, envelope=good_envelope),
        # 只有元数据：按源记录重读，hash 与记录不符 → 拒绝
        _failure(offset=2, record_sha256="0" * 64),
    ]
    published: list[tuple[str, dict]] = []

    async def fake_read(topic: str, *, idle_seconds: float):
        return failures

    async def fake_publish(topic, envelope, failure):
        published.append((topic, envelope))

    class _Reader:
        async def read(self, topic: str, partition: int, offset: int) -> bytes:
            return bad_record

        async def close(self) -> None:
            return None

    monkeypatch.setattr(replay_module, "_read_dlq", fake_read)
    monkeypatch.setattr(replay_module, "_publish", fake_publish)
    monkeypatch.setattr(replay_module, "_SourceReader", _Reader)

    result = asyncio.run(run(group="activity", failure_ids=None, event_ids=None,
                             source=None, limit=None, execute=True))
    assert result["published"] == 1 and result["rejected"] == 1
    assert published[0][0] == "lab.ticket-events.activity.replay.v1"
    assert published[0][1]["event_id"] == good_envelope["event_id"]
    rejected = [item for item in result["items"] if item.get("rejected")]
    assert "hash mismatch" in rejected[0]["rejected"]


def test_source_record_must_match_sha256(monkeypatch) -> None:
    record = b'{"event":"not valid"}'
    failure = _failure(offset=3, record_sha256=record_sha256(b"other"))

    class _Reader:
        async def read(self, topic: str, partition: int, offset: int) -> bytes:
            return record

        async def close(self) -> None:
            return None

    with pytest.raises(ReplayError):
        asyncio.run(replay_module.resolve_body(failure, _Reader()))


def test_source_reader_assign_may_be_synchronous(monkeypatch) -> None:
    """aiokafka 0.12 的 assign() 是同步方法，不能 await（否则 TypeError）。"""

    class _Record:
        def __init__(self, offset: int, value: bytes) -> None:
            self.offset = offset
            self.value = value

    class _FakeConsumer:
        def __init__(self) -> None:
            self.assigned = None
            self.seeked = None

        def assign(self, partitions):
            self.assigned = partitions

        async def beginning_offsets(self, partitions):
            return {partitions[0]: 5}

        async def end_offsets(self, partitions):
            return {partitions[0]: 50}

        async def seek(self, tp, offset):
            self.seeked = (tp, offset)

        async def getone(self):
            return _Record(7, b"payload")

    fake = _FakeConsumer()
    reader = replay_module._SourceReader()

    async def _ensure():
        return fake

    monkeypatch.setattr(reader, "_ensure", _ensure)
    assert asyncio.run(reader.read("lab.ticket-events.v1", 0, 7)) == b"payload"
    assert fake.seeked[1] == 7
