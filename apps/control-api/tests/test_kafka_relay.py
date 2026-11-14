"""K2：Relay 认领/发送/确认/退避/超时重建 Producer（纯 fake，不连 Kafka）。"""

from __future__ import annotations

import asyncio
import json
from uuid import uuid4

from app.kafka.relay import (
    Relay,
    _envelope_from,
    backoff_seconds,
    claim_one,
)


class _Result:
    def __init__(self, row=None) -> None:
        self._row = row

    def first(self):
        return self._row


class _Session:
    def __init__(self, claim_row=None) -> None:
        self.claim_row = claim_row
        self.calls: list[tuple[str, dict]] = []

    async def execute(self, statement, params=None):
        sql = str(statement)
        self.calls.append((sql, dict(params or {})))
        if "with candidate as" in sql:
            return _Result(self.claim_row)
        if "update control.outbox_events" in sql:
            return _Result((1,))
        return _Result()

    async def commit(self) -> None:
        return None


class _Ctx:
    def __init__(self, session: _Session) -> None:
        self.session = session

    async def __aenter__(self) -> _Session:
        return self.session

    async def __aexit__(self, *_exc) -> bool:
        return False


class _Producer:
    def __init__(self, fail: BaseException | None = None) -> None:
        self.fail = fail
        self.sent: list[tuple[str, bytes, bytes]] = []
        self.started = False
        self.stopped = False

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    async def send_and_wait(self, topic, value=None, key=None):
        if self.fail is not None:
            raise self.fail
        self.sent.append((topic, value, key))


def _claim_row(team: str, ticket: str, event_id: str, attempts: int = 2, payload=None):
    envelope = payload if payload is not None else {
        "event_id": event_id, "team_id": team, "aggregate_id": ticket,
        "event_type": "ticket.created", "schema_version": 1,
        "occurred_at": "2026-11-14T00:00:00Z", "ticket_sequence": 1, "payload": {},
    }
    return (7, team, event_id, "token-1", attempts, envelope)


def _relay(session: _Session, producer: _Producer) -> Relay:
    return Relay(session_factory=lambda: _Ctx(session), producer_factory=lambda: producer,
                 worker_id="w", destination="kafka.ticket-events.v1", topic="t")


def test_backoff_is_bounded() -> None:
    assert backoff_seconds(1) == 1
    assert backoff_seconds(2) == 2
    assert backoff_seconds(3) == 4
    assert backoff_seconds(99) == 30


def test_envelope_from_accepts_str_and_dict() -> None:
    team, ticket, event = str(uuid4()), str(uuid4()), str(uuid4())
    row = _claim_row(team, ticket, event)[5]
    assert _envelope_from(json.dumps(row))["event_id"] == event
    assert _envelope_from(row)["aggregate_id"] == ticket
    try:
        _envelope_from({"event_id": event})
    except ValueError:
        pass
    else:  # pragma: no cover - 明确失败而不是静默
        raise AssertionError("missing fields must raise")


def test_run_once_sends_stored_envelope_and_marks_done() -> None:
    team, ticket, event = str(uuid4()), str(uuid4()), str(uuid4())
    session = _Session(_claim_row(team, ticket, event))
    producer = _Producer()
    result = asyncio.run(_relay(session, producer).run_once())
    assert result["sent"] is True
    topic, value, key = producer.sent[0]
    assert topic == "t"
    assert json.loads(value)["event_id"] == event
    assert key == f"{team}:{ticket}".encode()
    assert any("state = 'done'" in s for s, _ in session.calls)


def test_send_failure_returns_to_pending_with_backoff() -> None:
    team, ticket, event = str(uuid4()), str(uuid4()), str(uuid4())
    session = _Session(_claim_row(team, ticket, event, attempts=2))
    producer = _Producer(fail=RuntimeError("broker down"))
    result = asyncio.run(_relay(session, producer).run_once())
    assert result["retried"] is True and result["backoff"] == 2
    retry = next(params for sql, params in session.calls if "last_error = :error" in sql)
    assert retry["error"] == "RuntimeError"


def test_bad_envelope_goes_dead() -> None:
    team, ticket, event = str(uuid4()), str(uuid4()), str(uuid4())
    session = _Session(_claim_row(team, ticket, event, payload={"event_id": event}))
    producer = _Producer()
    result = asyncio.run(_relay(session, producer).run_once())
    assert result["dead"] is True
    assert any("state = 'dead'" in s for s, _ in session.calls)


def test_timeout_resets_producer() -> None:
    team, ticket, event = str(uuid4()), str(uuid4()), str(uuid4())
    session = _Session(_claim_row(team, ticket, event))
    producer = _Producer(fail=TimeoutError())
    result = asyncio.run(_relay(session, producer).run_once())
    assert result["retried"] is True
    assert producer.stopped is True


def test_claim_one_returns_payload() -> None:
    team, ticket, event = str(uuid4()), str(uuid4()), str(uuid4())
    session = _Session(_claim_row(team, ticket, event))
    claimed = asyncio.run(claim_one(session, destination="d", worker_id="w"))
    assert claimed is not None
    assert claimed["event_id"] == event
    assert claimed["payload"]["aggregate_id"] == ticket


def test_claim_one_returns_none_when_empty() -> None:
    session = _Session(None)
    assert asyncio.run(claim_one(session, destination="d", worker_id="w")) is None
