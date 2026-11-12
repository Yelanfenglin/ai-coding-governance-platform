from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.db import get_session
from app.deps import AuthContext
from app.events import (
    DISPATCH_STATES,
    TICKET_TRANSITIONS,
    allocate_ticket_sequence,
    append_ticket_event,
    ensure_stream_cursor,
    is_valid_transition,
)
from app.main import app
from app.routes.conversations import ConversationCreate, create_conversation
from app.routes.tickets import TransitionRequest, transition_ticket
from app.security import token_hash

_NOW = datetime.now(UTC)


class _Result:
    def __init__(self, row: object = None, rows: list[object] | None = None) -> None:
        self._row = row
        self._rows = rows or []

    def first(self) -> object:
        return self._row

    def all(self) -> list[object]:
        return self._rows


class _Session:
    """按 SQL 片段返回预设结果，记录全部调用。"""

    def __init__(self, results: dict[str, object] | None = None) -> None:
        self.calls: list[tuple[str, object]] = []
        self.results = results or {}
        self._seq = 0

    async def execute(self, statement: object, params: object = None) -> _Result:
        sql = str(statement)
        self.calls.append((sql, params))
        if "returning next_sequence - 1" in sql:
            self._seq += 1
            return _Result(row=(self._seq,))
        for key, value in self.results.items():
            if key in sql:
                return value if isinstance(value, _Result) else _Result(row=value)
        return _Result()

    async def commit(self) -> None:
        self.calls.append(("commit", None))


async def _stub_session():
    yield _Session()


def _auth() -> AuthContext:
    return AuthContext(
        session_id=uuid4(), user_id=uuid4(), email="e@example.com",
        display_name="E", csrf_hash=token_hash("c"),
    )


def test_transition_whitelist() -> None:
    assert is_valid_transition("QUEUED", "DISPATCHING")
    assert not is_valid_transition("COMPLETED", "RUNNING")
    assert not is_valid_transition("FINISHED", "RUNNING")
    assert "RUNNING" in DISPATCH_STATES
    assert all(target in TICKET_TRANSITIONS for target in ("QUEUED", "COMPLETED"))


def test_cursor_allocates_consecutive_sequences() -> None:
    session = _Session()
    ticket = uuid4()
    got = [asyncio.run(allocate_ticket_sequence(session, ticket)) for _ in range(3)]
    assert got == [1, 2, 3]
    assert all("returning next_sequence - 1" in sql for sql, _ in session.calls)


def test_ensure_cursor_is_idempotent_upsert() -> None:
    session = _Session()
    asyncio.run(ensure_stream_cursor(session, uuid4()))
    sql = session.calls[0][0]
    assert "on conflict (stream_id) do nothing" in sql


def test_append_event_binds_sequence_and_json_payload() -> None:
    session = _Session()
    team, ticket = uuid4(), uuid4()
    sequence = asyncio.run(append_ticket_event(
        session, team_id=team, ticket_id=ticket, event_type="ticket.status_changed",
        payload={"from": "QUEUED", "to": "DISPATCHING"},
    ))
    assert sequence == 1
    insert = next((sql, params) for sql, params in session.calls
                  if "insert into control.ticket_events" in sql)
    assert insert[1]["seq"] == 1
    assert insert[1]["team"] == str(team)
    assert json.loads(insert[1]["payload"])["to"] == "DISPATCHING"


def test_conversations_require_auth() -> None:
    app.dependency_overrides[get_session] = _stub_session
    try:
        client = TestClient(app)
        response = client.post(
            f"/api/v1/teams/{uuid4()}/projects/{uuid4()}/conversations", json={"title": "T"}
        )
        assert response.status_code == 401
    finally:
        app.dependency_overrides.clear()


def test_conversation_create_checks_project_in_team_and_binds_owner() -> None:
    team, project = uuid4(), uuid4()
    auth = _auth()
    session = _Session({
        "select id from control.projects": (project,),
        "insert into control.conversations": (uuid4(), _NOW),
    })
    result = asyncio.run(create_conversation(team, project, ConversationCreate(title="T"),
                                             auth, session))
    assert result["team_id"] == str(team) and result["title"] == "T"
    assert any("team_id = :t" in sql for sql, _ in session.calls)
    insert = next((sql, params) for sql, params in session.calls
                  if "insert into control.conversations" in sql)
    assert insert[1]["u"] == str(auth.user_id)


def test_conversation_create_404_for_project_of_another_team() -> None:
    session = _Session()  # project 查询返回 None
    with pytest.raises(HTTPException) as exc:
        asyncio.run(create_conversation(uuid4(), uuid4(), ConversationCreate(title="T"),
                                        _auth(), session))
    assert exc.value.status_code == 404


def test_transition_rejects_purged_dispatch_with_410() -> None:
    session = _Session({"select status, prompt_storage": ("QUEUED", "purged")})
    with pytest.raises(HTTPException) as exc:
        asyncio.run(transition_ticket(uuid4(), uuid4(),
                                      TransitionRequest(to="DISPATCHING"), _auth(), session))
    assert exc.value.status_code == 410


def test_transition_rejects_illegal_state_with_409() -> None:
    session = _Session({"select status, prompt_storage": ("COMPLETED", "inline")})
    with pytest.raises(HTTPException) as exc:
        asyncio.run(transition_ticket(uuid4(), uuid4(),
                                      TransitionRequest(to="RUNNING"), _auth(), session))
    assert exc.value.status_code == 409


def test_transition_cas_conflict_returns_409() -> None:
    session = _Session({
        "select status, prompt_storage": ("QUEUED", "inline"),
        "returning id": None,  # UPDATE 影响 0 行
    })
    with pytest.raises(HTTPException) as exc:
        asyncio.run(transition_ticket(uuid4(), uuid4(),
                                      TransitionRequest(to="DISPATCHING"), _auth(), session))
    assert exc.value.status_code == 409
