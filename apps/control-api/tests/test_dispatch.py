from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest
from fastapi import HTTPException, Response
from fastapi.testclient import TestClient

import app.routes.dispatch as dispatch_route
from app.db import get_session
from app.deps import AuthContext
from app.dispatch_gate import DispatchGateError
from app.main import app
from app.routes.dispatch import DispatchRequest, dispatch_ticket
from app.security import token_hash


class _Result:
    def __init__(self, row: object = None, scalar: object = None) -> None:
        self._row = row
        self._scalar = scalar

    def first(self) -> object:
        return self._row

    def scalar(self) -> object:
        return self._scalar


class _Session:
    def __init__(self, results: dict[str, object] | None = None) -> None:
        self.calls: list[tuple[str, object]] = []
        self.results = results or {}

    async def execute(self, statement: object, params: object = None) -> _Result:
        sql = str(statement)
        self.calls.append((sql, params))
        if "returning next_sequence - 1" in sql:
            return _Result(row=(1,))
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
        session_id=uuid4(), user_id=uuid4(), email="x@example.com",
        display_name="X", csrf_hash=token_hash("c"),
    )


async def _gate_ok(_session) -> None:
    return None


async def _gate_blocked(_session) -> None:
    raise DispatchGateError("dispatch_disabled")


def _run(session: _Session, response: Response | None = None) -> dict[str, object]:
    return asyncio.run(dispatch_ticket(
        uuid4(), uuid4(), DispatchRequest(device_id=uuid4(), workspace_binding_id=uuid4()),
        response or Response(status_code=201), _auth(), session,
    ))


def test_dispatch_requires_auth() -> None:
    app.dependency_overrides[get_session] = _stub_session
    try:
        client = TestClient(app)
        response = client.post(
            f"/api/v1/teams/{uuid4()}/tickets/{uuid4()}/dispatch",
            json={"device_id": str(uuid4()), "workspace_binding_id": str(uuid4())},
        )
        assert response.status_code == 401
    finally:
        app.dependency_overrides.clear()


def test_gate_closed_returns_409(monkeypatch) -> None:
    monkeypatch.setattr(dispatch_route, "assert_dispatch_allowed", _gate_blocked)
    session = _Session()
    with pytest.raises(HTTPException) as exc:
        _run(session)
    assert exc.value.status_code == 409
    assert exc.value.detail == {"code": "dispatch_blocked", "reason": "dispatch_disabled"}
    assert not any("insert into control.assignments" in sql for sql, _ in session.calls)


def test_existing_active_assignment_is_reused(monkeypatch) -> None:
    monkeypatch.setattr(dispatch_route, "assert_dispatch_allowed", _gate_ok)
    session = _Session({
        "select status, prompt_storage, project_id from control.tickets":
            ("DISPATCHING", "inline", uuid4()),
        "select id, attempt_no, lease_epoch, state from control.assignments":
            (uuid4(), 2, 3, "CLAIMED"),
    })
    response = Response(status_code=201)
    result = _run(session, response)
    assert response.status_code == 200
    assert result["reused"] is True and result["attempt_no"] == 2
    assert not any("insert into control.assignments" in sql for sql, _ in session.calls)


def test_purged_prompt_is_410(monkeypatch) -> None:
    monkeypatch.setattr(dispatch_route, "assert_dispatch_allowed", _gate_ok)
    session = _Session({
        "select status, prompt_storage, project_id from control.tickets":
            ("QUEUED", "purged", uuid4()),
    })
    with pytest.raises(HTTPException) as exc:
        _run(session)
    assert exc.value.status_code == 410


def test_terminal_ticket_is_409(monkeypatch) -> None:
    monkeypatch.setattr(dispatch_route, "assert_dispatch_allowed", _gate_ok)
    session = _Session({
        "select status, prompt_storage, project_id from control.tickets":
            ("COMPLETED", "inline", uuid4()),
    })
    with pytest.raises(HTTPException) as exc:
        _run(session)
    assert exc.value.status_code == 409


def test_unknown_workspace_binding_is_404(monkeypatch) -> None:
    monkeypatch.setattr(dispatch_route, "assert_dispatch_allowed", _gate_ok)
    session = _Session({
        "select status, prompt_storage, project_id from control.tickets":
            ("QUEUED", "inline", uuid4()),
        "select workspace_identity_hash from control.workspace_bindings": None,
    })
    with pytest.raises(HTTPException) as exc:
        _run(session)
    assert exc.value.status_code == 404


def test_dispatch_creates_event_command_and_assignment(monkeypatch) -> None:
    monkeypatch.setattr(dispatch_route, "assert_dispatch_allowed", _gate_ok)
    session = _Session({
        "select status, prompt_storage, project_id from control.tickets":
            ("QUEUED", "inline", uuid4()),
        "select id, attempt_no, lease_epoch, state from control.assignments": None,
        "select workspace_identity_hash from control.workspace_bindings": ("hash-1",),
        "coalesce(max(attempt_no), 0) + 1,": _Result(row=(1, 1)),
    })
    result = _run(session)
    assert result["reused"] is False and result["attempt_no"] == 1
    assert result["lease_epoch"] == 1 and result["ticket_sequence"] == 1
    sqls = [sql for sql, _ in session.calls]
    assert any("insert into control.domain_events" in sql for sql in sqls)
    assert any("insert into control.assignments" in sql for sql in sqls)
    assert any("insert into control.dispatch_commands" in sql for sql in sqls)
    assert any("update control.tickets set status = 'DISPATCHING'" in sql for sql in sqls)
    assert any(call[0] == "commit" for call in session.calls)
