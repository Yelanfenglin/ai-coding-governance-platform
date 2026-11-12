from __future__ import annotations

import asyncio
from uuid import uuid4

import app.dispatch_service as dispatch_service
from app.dispatch_service import claim_assignment


class _Gate:
    def __init__(self, allowed: bool, reason: str | None = None) -> None:
        self.allowed = allowed
        self.reason = reason


class _Result:
    def __init__(self, row: object = None) -> None:
        self._row = row

    def first(self) -> object:
        return self._row

    def all(self) -> list[object]:
        return []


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


async def _gate_ok(_session) -> _Gate:
    return _Gate(True)


async def _gate_closed(_session) -> _Gate:
    return _Gate(False, "dispatch_disabled")


def _run(session: _Session, epoch: int = 1) -> dict[str, object]:
    return asyncio.run(claim_assignment(
        session, device_id=uuid4(), assignment_id=uuid4(), lease_epoch=epoch))


def test_claim_blocked_by_dispatch_gate(monkeypatch) -> None:
    monkeypatch.setattr(dispatch_service, "evaluate_dispatch_gate", _gate_closed)
    session = _Session({"select team_id from control.device_team_grants": (uuid4(),)})
    result = _run(session)
    assert result == {"ok": False, "code": 4409,
                      "detail": "dispatch gate closed: dispatch_disabled"}
    assert not any("update control.assignments" in sql for sql, _ in session.calls)


def test_device_without_grant_is_4403(monkeypatch) -> None:
    monkeypatch.setattr(dispatch_service, "evaluate_dispatch_gate", _gate_ok)
    session = _Session({"select team_id from control.device_team_grants": None})
    assert _run(session)["code"] == 4403


def test_repeat_claim_returns_existing_without_new_lease(monkeypatch) -> None:
    monkeypatch.setattr(dispatch_service, "evaluate_dispatch_gate", _gate_ok)
    session = _Session({
        "select team_id from control.device_team_grants": (uuid4(),),
        "select ticket_id, state, lease_epoch, attempt_no from control.assignments":
            (uuid4(), "CLAIMED", 2, 1),
    })
    result = _run(session, epoch=2)
    assert result["ok"] is True and result["already"] is True
    assert result["lease_epoch"] == 2
    assert not any("insert into control.assignment_leases" in sql for sql, _ in session.calls)


def test_stale_epoch_is_409(monkeypatch) -> None:
    monkeypatch.setattr(dispatch_service, "evaluate_dispatch_gate", _gate_ok)
    session = _Session({
        "select team_id from control.device_team_grants": (uuid4(),),
        "select ticket_id, state, lease_epoch, attempt_no from control.assignments":
            (uuid4(), "OFFERED", 2, 1),
    })
    result = _run(session, epoch=1)
    assert result["code"] == 409 and "epoch" in str(result["detail"])


def test_non_offered_assignment_is_409(monkeypatch) -> None:
    monkeypatch.setattr(dispatch_service, "evaluate_dispatch_gate", _gate_ok)
    session = _Session({
        "select team_id from control.device_team_grants": (uuid4(),),
        "select ticket_id, state, lease_epoch, attempt_no from control.assignments":
            (uuid4(), "FAILED", 1, 1),
    })
    assert _run(session)["code"] == 409


def test_claim_cas_creates_lease_and_event(monkeypatch) -> None:
    monkeypatch.setattr(dispatch_service, "evaluate_dispatch_gate", _gate_ok)
    assignment, ticket = uuid4(), uuid4()
    session = _Session({
        "select team_id from control.device_team_grants": (uuid4(),),
        "select ticket_id, state, lease_epoch, attempt_no from control.assignments":
            (ticket, "OFFERED", 1, 1),
        "update control.assignments set state = 'CLAIMED'": (assignment,),
    })
    result = _run(session, epoch=1)
    assert result["ok"] is True and result["already"] is False
    assert result["ticket_sequence"] == 1
    sqls = [sql for sql, _ in session.calls]
    assert any("insert into control.assignment_leases" in sql for sql in sqls)
    assert any("update control.dispatch_commands set state = 'acked'" in sql for sql in sqls)
    assert session.calls[-1][0] == "commit"


def test_claim_losing_race_is_409(monkeypatch) -> None:
    monkeypatch.setattr(dispatch_service, "evaluate_dispatch_gate", _gate_ok)
    session = _Session({
        "select team_id from control.device_team_grants": (uuid4(),),
        "select ticket_id, state, lease_epoch, attempt_no from control.assignments":
            (uuid4(), "OFFERED", 1, 1),
        "update control.assignments set state = 'CLAIMED'": None,
    })
    assert _run(session)["code"] == 409
