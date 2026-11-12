from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.db import get_session
from app.deps import AuthContext
from app.main import app
from app.routes.tickets import ticket_audit
from app.security import token_hash


class _Result:
    def __init__(self, rows: list[object] | None = None, row: object = None) -> None:
        self._rows = rows or []
        self._row = row

    def all(self) -> list[object]:
        return self._rows

    def first(self) -> object:
        return self._row


class _Session:
    def __init__(self, ticket: object, events: list[tuple], audits: list[tuple]) -> None:
        self.ticket = ticket
        self.events = events
        self.audits = audits
        self.calls: list[tuple[str, object]] = []

    async def execute(self, statement: object, params: object = None) -> _Result:
        sql = str(statement)
        self.calls.append((sql, params))
        if "select id from control.tickets" in sql:
            return _Result(row=self.ticket)
        if "from control.ticket_events" in sql:
            return _Result(rows=self.events)
        if "from control.audit_events" in sql:
            return _Result(rows=self.audits)
        return _Result()

    async def commit(self) -> None:
        return None


async def _stub_session():
    yield _Session(None, [], [])


def _auth() -> AuthContext:
    return AuthContext(
        session_id=uuid4(), user_id=uuid4(), email="a@example.com",
        display_name="A", csrf_hash=token_hash("c"),
    )


def test_audit_requires_authentication() -> None:
    app.dependency_overrides[get_session] = _stub_session
    try:
        client = TestClient(app)
        response = client.get(f"/api/v1/teams/{uuid4()}/tickets/{uuid4()}/audit")
        assert response.status_code == 401
    finally:
        app.dependency_overrides.clear()


def test_unknown_ticket_is_404() -> None:
    session = _Session(None, [], [])
    with pytest.raises(HTTPException) as exc:
        asyncio.run(ticket_audit(uuid4(), uuid4(), _auth(), session))
    assert exc.value.status_code == 404


def test_merges_ticket_events_and_audit_events_in_time_order() -> None:
    ticket = uuid4()
    base = datetime.now(UTC)
    events = [(1, "ticket.created", {"a": 1}, base)]
    audits = [
        ("ticket.dispatched", "ticket", ticket, {"by": "u"}, "allow",
         base + timedelta(seconds=1))
    ]
    result = asyncio.run(ticket_audit(uuid4(), ticket, _auth(), _Session(ticket, events, audits)))
    timeline = result["timeline"]
    assert [e["source"] for e in timeline] == ["ticket_event", "audit_event"]
    assert timeline[0]["sequence"] == 1
    assert timeline[1]["type"] == "ticket.dispatched"


def test_audit_rows_are_team_scoped() -> None:
    ticket = uuid4()
    session = _Session(ticket, [], [])
    asyncio.run(ticket_audit(uuid4(), ticket, _auth(), session))
    audit_sql, params = next(
        (sql, params) for sql, params in session.calls if "from control.audit_events" in sql
    )
    assert "team_id = :t" in audit_sql
    assert params["id"] == str(ticket)
