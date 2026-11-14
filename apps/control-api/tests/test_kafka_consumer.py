"""K3 消费者：解码、幂等、位点时序、存储不可用回退（纯 fake，不连 Kafka/PG）。"""

from __future__ import annotations

import asyncio
import json
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy.exc import OperationalError

import app.kafka.consumer as consumer_module
from app.kafka.consumer import EventConsumer, PayloadError, decode_envelope
from app.kafka.contracts import build_envelope, content_hash


class _Result:
    def __init__(self, row=None) -> None:
        self._row = row

    def first(self):
        return self._row


class _Session:
    def __init__(self, *, fresh: bool = True, existing_hash: str | None = None,
                 fail_on: str | None = None, fail_times: int = 0,
                 fail_exc: BaseException | None = None) -> None:
        self.fresh = fresh
        self.existing_hash = existing_hash
        self.fail_on = fail_on
        self.fail_times = fail_times
        self.fail_exc = fail_exc or OperationalError("stmt", {}, Exception("store down"))
        self.calls: list[tuple[str, dict]] = []
        self.committed = False
        self.rolled_back = False

    async def execute(self, statement: Any, params: Any = None):
        sql = str(statement)
        self.calls.append((sql, dict(params or {})))
        if self.fail_on and self.fail_on in sql and self.fail_times > 0:
            self.fail_times -= 1
            raise self.fail_exc
        if "insert into control.processed_events" in sql:
            return _Result(("e",) if self.fresh else None)
        if "select payload_hash" in sql:
            return _Result((self.existing_hash,) if self.existing_hash else None)
        return _Result()

    async def commit(self) -> None:
        self.committed = True

    async def rollback(self) -> None:
        self.rolled_back = True


class _Ctx:
    def __init__(self, session: _Session) -> None:
        self.session = session

    async def __aenter__(self) -> _Session:
        return self.session

    async def __aexit__(self, *_exc) -> bool:
        return False


class _TP:
    def __init__(self, partition: int) -> None:
        self.partition = partition

    def __hash__(self) -> int:
        return hash(self.partition)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _TP) and other.partition == self.partition

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"TP({self.partition})"


class _Msg:
    def __init__(self, offset: int, value: bytes) -> None:
        self.offset = offset
        self.value = value


class _FakeConsumer:
    def __init__(self, batches: dict[_TP, list[_Msg]]) -> None:
        self.batches = batches
        self.commits: list[dict] = []
        self.seeks: list[tuple[_TP, int]] = []
        self.listener = None

    def subscribe(self, topics, listener=None) -> None:
        self.listener = listener

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def committed(self, tp):
        return None

    async def seek_to_beginning(self, tp) -> None:
        return None

    async def seek(self, tp, offset: int) -> None:
        self.seeks.append((tp, offset))

    async def getmany(self, timeout_ms: int = 1000, max_records: int = 100):
        return self.batches

    async def commit(self, offsets) -> None:
        self.commits.append(offsets)


def _envelope(**overrides: Any) -> dict[str, Any]:
    envelope = build_envelope(
        team_id=uuid4(), ticket_id=uuid4(), ticket_sequence=3,
        event_type="ticket.created", payload={},
    )
    envelope.update(overrides)
    return envelope


def _consumer(
    session: _Session,
    batches: dict[_TP, list[_Msg]],
    handler,
    *,
    tp: _TP | None = None,
) -> tuple[EventConsumer, _FakeConsumer]:
    fake = _FakeConsumer(batches)
    consumer = EventConsumer(
        group_id="lab-ticket-stats-v1",
        handler=handler,
        session_factory=lambda: _Ctx(session),
        consumer_factory=lambda: fake,
        topic="lab.ticket-events.v1",
        worker_id="w",
    )
    if tp is not None:
        consumer._assigned.add(tp)  # 模拟重平衡后已分配
    return consumer, fake


async def _noop(_session, _envelope) -> None:
    return None


def _offset(fake: _FakeConsumer, tp: _TP) -> int:
    """提交值在装了 aiokafka 时是 OffsetAndMetadata，单测环境降级为 int。"""
    value = fake.commits[0][tp]
    return int(getattr(value, "offset", value))


# ---- 解码 ---------------------------------------------------------------

@pytest.mark.parametrize(
    "raw, reason",
    [
        (b"", "empty"),
        (b"not json", "not valid UTF-8 JSON"),
        (b"[]", "object"),
        (json.dumps({"event_id": str(uuid4())}).encode(), "missing"),
        (json.dumps({**_envelope(), "schema_version": 99}).encode(), "schema_version"),
        (json.dumps({**_envelope(), "event_type": "ticket.unknown"}).encode(), "event_type"),
        (json.dumps({**_envelope(), "aggregate_type": "project"}).encode(), "aggregate_type"),
        (json.dumps({**_envelope(), "event_id": "/home/private.key"}).encode(), "UUID"),
    ],
)
def test_decode_envelope_rejects_bad_messages(raw: bytes, reason: str) -> None:
    with pytest.raises(PayloadError) as exc:
        decode_envelope(raw)
    assert reason in str(exc.value)


def test_decode_envelope_rejects_oversized_message() -> None:
    with pytest.raises(PayloadError) as exc:
        decode_envelope(b"x" * (33 * 1024))
    assert "size cap" in str(exc.value)


def test_decode_envelope_accepts_contract_output() -> None:
    envelope = _envelope()
    assert decode_envelope(json.dumps(envelope).encode())["event_id"] == envelope["event_id"]


# ---- 投影与位点 ---------------------------------------------------------

def test_applied_message_commits_offset_after_projection() -> None:
    tp = _TP(0)
    envelope = _envelope()
    session = _Session(fresh=True)
    seen: list[bool] = []

    async def handler(s, _env):
        # 投影写入时，收件记录必须已在同一事务里插入
        seen.append(any("insert into control.processed_events" in sql for sql, _ in s.calls))

    consumer, fake = _consumer(
        session, {tp: [_Msg(1, json.dumps(envelope).encode())]}, handler, tp=tp)
    stats = asyncio.run(consumer.poll_once())

    assert stats["applied"] == 1 and stats["committed"] == 1
    assert seen == [True]
    assert session.committed is True
    # 位点提交在 PG 提交之后，且是 last+1
    assert _offset(fake, tp) == 2


def test_duplicate_message_skips_projection_but_advances_offset() -> None:
    tp = _TP(0)
    envelope = _envelope()
    session = _Session(fresh=False, existing_hash=content_hash(envelope))
    calls: list[str] = []

    async def handler(_s, env):
        calls.append(env["event_id"])

    consumer, fake = _consumer(
        session, {tp: [_Msg(5, json.dumps(envelope).encode())]}, handler, tp=tp)
    stats = asyncio.run(consumer.poll_once())

    assert stats["duplicate"] == 1
    assert calls == []
    assert _offset(fake, tp) == 6


def test_same_event_id_different_payload_goes_to_dead_letter() -> None:
    tp = _TP(0)
    envelope = _envelope()
    session = _Session(fresh=False, existing_hash="0" * 64)
    calls: list[str] = []

    async def handler(_s, env):
        calls.append(env["event_id"])

    consumer, fake = _consumer(
        session, {tp: [_Msg(0, json.dumps(envelope).encode())]}, handler, tp=tp)
    stats = asyncio.run(consumer.poll_once())

    assert stats["dead"] == 1
    assert calls == []
    assert session.rolled_back is True
    assert any("control_lab.consumer_dead_letters" in sql for sql, _ in session.calls)
    dead = next(params for sql, params in session.calls
                if "control_lab.consumer_dead_letters" in sql)
    assert dead["reason"] == "PayloadConflict"
    assert _offset(fake, tp) == 1


def test_undecodable_message_is_dead_lettered_and_offset_advances() -> None:
    tp = _TP(0)
    session = _Session()
    consumer, fake = _consumer(session, {tp: [_Msg(0, b"not json")]}, _noop, tp=tp)
    stats = asyncio.run(consumer.poll_once())

    assert stats["dead"] == 1
    dead = next(params for sql, params in session.calls
                if "control_lab.consumer_dead_letters" in sql)
    assert dead["event_id"] is None and dead["reason"] == "PayloadError"
    # 死信只存脱敏摘要，不留原始正文
    assert "not json" not in dead["payload"]
    assert _offset(fake, tp) == 1


def test_store_unavailable_rewinds_without_committing() -> None:
    tp = _TP(0)
    envelope = _envelope()
    session = _Session(fail_on="insert into control.processed_events", fail_times=99)
    consumer, fake = _consumer(
        session, {tp: [_Msg(4, json.dumps(envelope).encode())]}, _noop, tp=tp)
    stats = asyncio.run(consumer.poll_once())

    assert stats["paused"] == 1
    assert fake.commits == []
    assert fake.seeks == [(tp, 4)]
    assert not any("control_lab.consumer_dead_letters" in sql for sql, _ in session.calls)


def test_transient_error_is_retried_then_applied(monkeypatch) -> None:
    monkeypatch.setattr(consumer_module, "_backoff_seconds", lambda _attempt: 0.0)
    tp = _TP(0)
    envelope = _envelope()
    session = _Session(
        fail_on="insert into control.processed_events", fail_times=1,
        fail_exc=RuntimeError("transient"),
    )
    consumer, fake = _consumer(
        session, {tp: [_Msg(0, json.dumps(envelope).encode())]}, _noop, tp=tp)
    stats = asyncio.run(consumer.poll_once())

    assert stats["applied"] == 1 and _offset(fake, tp) == 1


def test_empty_batch_does_not_commit() -> None:
    tp = _TP(0)
    session = _Session()
    consumer, fake = _consumer(session, {tp: []}, _noop, tp=tp)
    stats = asyncio.run(consumer.poll_once())

    assert stats["messages"] == 0 and fake.commits == []
