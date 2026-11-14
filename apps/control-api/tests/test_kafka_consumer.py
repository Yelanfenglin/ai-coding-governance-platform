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


class _Publisher:
    """DLQ 发布替身：记录顺序，可注入失败。"""

    def __init__(self, fail: BaseException | None = None) -> None:
        self.published: list[dict] = []
        self.fail = fail
        self.closed = False
        self.order: list[str] = []

    async def publish(self, failure: dict) -> None:
        if self.fail is not None:
            raise self.fail
        self.order.append("dlq")
        self.published.append(failure)

    async def close(self) -> None:
        self.closed = True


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
        self.topics: list[str] = []
        self.order: list[str] = []

    def subscribe(self, topics, listener=None) -> None:
        self.topics = list(topics)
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
        self.order.append("commit")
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
    publisher: _Publisher | None = None,
) -> tuple[EventConsumer, _FakeConsumer, _Publisher]:
    fake = _FakeConsumer(batches)
    pub = publisher or _Publisher()
    consumer = EventConsumer(
        group_id="lab-ticket-stats-v1",
        group_key="stats",
        handler=handler,
        session_factory=lambda: _Ctx(session),
        consumer_factory=lambda: fake,
        dlq_publisher=pub,
        topic="lab.ticket-events.v1",
        worker_id="w",
    )
    if tp is not None:
        consumer._assigned.add(tp)  # 模拟重平衡后已分配
    return consumer, fake, pub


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
        (json.dumps({"event_id": str(uuid4())}).encode(), "event_type"),
        (json.dumps({**_envelope(), "schema_version": 99}).encode(), "schema_version"),
        (json.dumps({**_envelope(), "event_type": "ticket.unknown"}).encode(), "event_type"),
        (json.dumps({**_envelope(), "aggregate_type": "project"}).encode(), "aggregate_type"),
        (json.dumps({**_envelope(), "event_id": "/home/private.key"}).encode(), "UUID"),
        (json.dumps({**_envelope(), "prompt": "sensitive"}).encode(), "unknown fields"),
        (json.dumps({**_envelope(), "payload": {"prompt": "sensitive"}}).encode(),
         "unknown fields"),
        (json.dumps({**_envelope(), "occurred_at": "not-a-time"}).encode(), "ISO-8601"),
        (json.dumps({**_envelope(), "ticket_sequence": "3"}).encode(), "ticket_sequence"),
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

    consumer, fake, pub = _consumer(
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

    consumer, fake, pub = _consumer(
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

    consumer, fake, pub = _consumer(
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
    consumer, fake, pub = _consumer(session, {tp: [_Msg(0, b"not json")]}, _noop, tp=tp)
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
    consumer, fake, pub = _consumer(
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
    consumer, fake, pub = _consumer(
        session, {tp: [_Msg(0, json.dumps(envelope).encode())]}, _noop, tp=tp)
    stats = asyncio.run(consumer.poll_once())

    assert stats["applied"] == 1 and _offset(fake, tp) == 1


def test_empty_batch_does_not_commit() -> None:
    tp = _TP(0)
    session = _Session()
    consumer, fake, pub = _consumer(session, {tp: []}, _noop, tp=tp)
    stats = asyncio.run(consumer.poll_once())

    assert stats["messages"] == 0 and fake.commits == []


# ---- K4：DLQ 与重放（顺序、失败语义、正文边界） -------------------------

def test_consumer_subscribes_to_main_and_own_replay_topic() -> None:
    tp = _TP(0)
    consumer, fake, _pub = _consumer(_Session(), {tp: []}, _noop, tp=tp)
    asyncio.run(consumer.start())
    assert fake.topics == [
        "lab.ticket-events.v1", "lab.ticket-events.stats.replay.v1"]


def test_dead_letter_is_published_before_offset_commit() -> None:
    """先拿到 DLQ ACK，再提交源 offset（计划 §7.2 的处理顺序）。"""
    tp = _TP(0)
    consumer, fake, pub = _consumer(_Session(), {tp: [_Msg(0, b"not json")]}, _noop, tp=tp)
    fake.order = pub.order
    asyncio.run(consumer.poll_once())
    assert pub.order == ["dlq", "commit"]


def test_dlq_unavailable_pauses_without_committing() -> None:
    """DLQ 不可用时暂停分区、退回该条，绝不跳过消息。"""
    tp = _TP(0)
    publisher = _Publisher(fail=ConnectionError("dlq down"))
    consumer, fake, _pub = _consumer(
        _Session(), {tp: [_Msg(7, b"not json")]}, _noop, tp=tp, publisher=publisher)
    stats = asyncio.run(consumer.poll_once())
    assert stats["paused"] == 1
    assert fake.commits == [] and fake.seeks == [(tp, 7)]
    assert publisher.published == []


def test_contract_failure_dead_letter_has_metadata_only() -> None:
    tp = _TP(0)
    raw = b"not json but maybe sensitive prompt text"
    consumer, _fake, pub = _consumer(_Session(), {tp: [_Msg(3, raw)]}, _noop, tp=tp)
    asyncio.run(consumer.poll_once())

    failure = pub.published[0]
    assert failure["error_category"] == "contract"
    assert failure["event_id"] is None
    assert failure["source_offset"] == 3
    assert "envelope" not in failure and "envelope_sha256" not in failure
    assert failure["record_bytes"] == len(raw)
    # 原始正文（含任何文本摘要）都不得进入死信
    assert "sensitive prompt" not in json.dumps(failure, ensure_ascii=False)


def test_conflict_dead_letter_carries_replayable_envelope() -> None:
    tp = _TP(0)
    envelope = _envelope()
    session = _Session(fresh=False, existing_hash="0" * 64)
    consumer, _fake, pub = _consumer(
        session, {tp: [_Msg(1, json.dumps(envelope).encode())]}, _noop, tp=tp)
    asyncio.run(consumer.poll_once())

    failure = pub.published[0]
    assert failure["error_category"] == "conflict"
    assert failure["envelope"] == envelope
    assert failure["envelope_sha256"] == content_hash(envelope)


def test_rewind_tolerates_synchronous_seek() -> None:
    """aiokafka 0.12 的 seek() 是同步方法，_rewind 不能无条件 await。"""

    class _SyncSeek(_FakeConsumer):
        def seek(self, tp, offset: int) -> None:  # 同步实现
            self.seeks.append((tp, offset))

    tp = _TP(0)
    fake = _SyncSeek({tp: []})
    consumer = EventConsumer(
        group_id="lab-ticket-stats-v1", group_key="stats", handler=_noop,
        session_factory=lambda: _Ctx(_Session()), consumer_factory=lambda: fake,
        dlq_publisher=_Publisher(), topic="lab.ticket-events.v1", worker_id="w",
    )
    consumer._consumer = fake
    asyncio.run(consumer._rewind(tp, 3))
    assert fake.seeks == [(tp, 3)]


def test_extra_fields_are_dead_lettered_without_body() -> None:
    """未知根字段可能夹带 Prompt/Diff：按合约拒绝，只留元数据。"""
    tp = _TP(0)
    tampered = {**_envelope(), "prompt": "sensitive prompt", "diff": "--- a/secret"}
    raw = json.dumps(tampered).encode()
    consumer, _fake, pub = _consumer(_Session(), {tp: [_Msg(0, raw)]}, _noop, tp=tp)
    asyncio.run(consumer.poll_once())

    failure = pub.published[0]
    assert failure["error_category"] == "contract"
    assert "envelope" not in failure
    assert "sensitive prompt" not in json.dumps(failure, ensure_ascii=False)


def test_failure_in_one_partition_does_not_drop_other_batches() -> None:
    """getmany 已推进所有分区 position；失败分区只回退自己，其他分区必须照常处理。"""
    bad_tp, good_tp = _TP(0), _TP(1)
    envelope = _envelope()
    batches = {
        bad_tp: [_Msg(0, b"not json")],
        good_tp: [_Msg(0, json.dumps(envelope).encode())],
    }
    publisher = _Publisher(fail=ConnectionError("dlq down"))
    consumer, fake, _pub = _consumer(
        _Session(), batches, _noop, tp=bad_tp, publisher=publisher)
    consumer._assigned.add(good_tp)
    stats = asyncio.run(consumer.poll_once())

    assert stats["paused"] == 1
    # 坏分区回退到失败位置，且未提交
    assert fake.seeks == [(bad_tp, 0)]
    # 另一个分区照常处理并提交到 1
    assert stats["applied"] == 1
    assert fake.commits and fake.commits[0][good_tp] == 1
    assert bad_tp not in fake.commits[0]


def test_unhashable_enum_value_is_dead_lettered_not_raised() -> None:
    """合约校验必须把 `from=[]` 判为 ContractError → DLQ，而不是抛 TypeError 卡住分区。"""
    tp = _TP(0)
    envelope = _envelope()
    envelope["event_type"] = "ticket.status_changed"
    envelope["payload"] = {"from": [], "to": "RUNNING"}
    consumer, fake, pub = _consumer(
        _Session(), {tp: [_Msg(0, json.dumps(envelope).encode())]}, _noop, tp=tp)
    stats = asyncio.run(consumer.poll_once())

    assert stats["dead"] == 1 and stats["paused"] == 0
    assert pub.published[0]["error_category"] == "contract"
    assert "envelope" not in pub.published[0]
    assert _offset(fake, tp) == 1
