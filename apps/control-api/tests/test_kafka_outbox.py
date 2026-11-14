"""K1：同事务入队（domain_events + outbox_events），开关/类型/幂等。"""

from __future__ import annotations

import asyncio
import json
from uuid import uuid4

from app.kafka.contracts import event_id_for
from app.kafka.outbox import enqueue_integration_event
from app.settings import settings


class _Result:
    def first(self):
        return None


class _Session:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def execute(self, statement, params=None):
        self.calls.append((str(statement), dict(params or {})))
        return _Result()


def _enqueue(session: _Session, *, event_type="ticket.dispatched", ticket_sequence=3):
    return asyncio.run(enqueue_integration_event(
        session,
        team_id=uuid4(), ticket_id=uuid4(), ticket_sequence=ticket_sequence,
        event_type=event_type,
        payload={"assignment_id": str(uuid4()), "lease_epoch": 1},
    ))


def test_disabled_writes_nothing(monkeypatch) -> None:
    monkeypatch.setattr(settings, "kafka_events_enabled", False)
    session = _Session()
    assert _enqueue(session) is None
    assert session.calls == []


def test_supported_type_writes_domain_and_outbox(monkeypatch) -> None:
    monkeypatch.setattr(settings, "kafka_events_enabled", True)
    monkeypatch.setattr(settings, "kafka_destination", "kafka.ticket-events.v1")
    session = _Session()
    assignment = str(uuid4())
    event_id = asyncio.run(enqueue_integration_event(
        session, team_id=uuid4(), ticket_id=uuid4(), ticket_sequence=3,
        event_type="ticket.dispatched",
        payload={"assignment_id": assignment, "lease_epoch": 1},
    ))
    assert event_id is not None
    assert len(session.calls) == 2
    domain_sql, domain_params = session.calls[0]
    outbox_sql, outbox_params = session.calls[1]
    assert "insert into control.domain_events" in domain_sql
    assert "on conflict (event_id) do nothing" in domain_sql
    stored = json.loads(domain_params["payload"])
    assert stored["payload"] == {"assignment_id": assignment, "lease_epoch": 1}
    assert "reason" not in stored["payload"]
    assert "insert into control.outbox_events" in outbox_sql
    assert "on conflict (event_id, destination) do nothing" in outbox_sql
    assert outbox_params["dest"] == "kafka.ticket-events.v1"


def test_event_id_is_deterministic(monkeypatch) -> None:
    monkeypatch.setattr(settings, "kafka_events_enabled", True)
    team, ticket = uuid4(), uuid4()

    async def run() -> str:
        session = _Session()
        return await enqueue_integration_event(
            session, team_id=team, ticket_id=ticket, ticket_sequence=9,
            event_type="ticket.completed", payload={"assignment_id": str(uuid4())},
        )

    first = asyncio.run(run())
    second = asyncio.run(run())
    assert first == second == str(event_id_for(
        team_id=team, ticket_id=ticket, ticket_sequence=9,
        event_type="ticket.completed"))


def test_unsupported_type_writes_nothing(monkeypatch) -> None:
    monkeypatch.setattr(settings, "kafka_events_enabled", True)
    session = _Session()
    assert _enqueue(session, event_type="ticket.prompt_purged") is None
    assert session.calls == []
