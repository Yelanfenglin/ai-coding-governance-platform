"""D5-4 第一批：重排与旧 epoch 拒绝（测试先行）。

覆盖：
1. 只有 FAILED / INTERRUPTED 的 attempt 允许重排；
2. 重排后 attempt_no+1、lease_epoch+1；
3. effect_status='unknown' 禁止自动重派；
4. 旧 attempt 的 claim 必须 409；
5. 旧 epoch 的 ack 上报必须被拒。
"""

from __future__ import annotations

import asyncio
from uuid import uuid4

import app.dispatch_service as dispatch_service
from app.dispatch_service import ack_events, claim_assignment, retry_assignment


class _Gate:
    def __init__(self, allowed: bool, reason: str | None = None) -> None:
        self.allowed = allowed
        self.reason = reason


class _Result:
    def __init__(self, row: object = None, scalar: object = None) -> None:
        self._row = row
        self._scalar = scalar

    def first(self) -> object:
        return self._row

    def scalar(self) -> object:
        return self._scalar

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


def _latest(state: str, attempt: int, epoch: int, effect: str = "none") -> tuple:
    return (uuid4(), attempt, epoch, state, effect, uuid4(), uuid4(), "hash-1")


def _retry(session: _Session) -> dict[str, object]:
    return asyncio.run(retry_assignment(session, team_id=uuid4(), ticket_id=uuid4()))


def test_retry_rejects_attempt_that_is_still_active(monkeypatch) -> None:
    monkeypatch.setattr(dispatch_service, "evaluate_dispatch_gate", _gate_ok)
    session = _Session({
        "select status, prompt_storage, project_id from control.tickets":
            ("DISPATCHING", "inline", uuid4()),
        "from control.assignments where team_id = :t and ticket_id = :ticket":
            _latest("CLAIMED", 1, 1),
    })
    assert _retry(session)["code"] == 409


def test_retry_increments_attempt_and_epoch(monkeypatch) -> None:
    monkeypatch.setattr(dispatch_service, "evaluate_dispatch_gate", _gate_ok)
    session = _Session({
        "select status, prompt_storage, project_id from control.tickets":
            ("FAILED", "inline", uuid4()),
        "from control.assignments where team_id = :t and ticket_id = :ticket":
            _latest("FAILED", 2, 3),
    })
    result = _retry(session)
    assert result["ok"] is True
    assert result["attempt_no"] == 3 and result["lease_epoch"] == 4
    insert = next(params for sql, params in session.calls
                  if "insert into control.assignments" in sql)
    assert insert["attempt"] == 3 and insert["epoch"] == 4
    assert any("insert into control.dispatch_commands" in sql for sql, _ in session.calls)


def test_retry_blocked_when_effect_is_unknown(monkeypatch) -> None:
    monkeypatch.setattr(dispatch_service, "evaluate_dispatch_gate", _gate_ok)
    session = _Session({
        "select status, prompt_storage, project_id from control.tickets":
            ("FAILED", "inline", uuid4()),
        "from control.assignments where team_id = :t and ticket_id = :ticket":
            _latest("FAILED", 1, 1, effect="unknown"),
    })
    result = _retry(session)
    assert result["code"] == 409 and "effect" in str(result["detail"]).lower()
    assert not any("insert into control.assignments" in sql for sql, _ in session.calls)


def test_old_attempt_claim_is_rejected(monkeypatch) -> None:
    monkeypatch.setattr(dispatch_service, "evaluate_dispatch_gate", _gate_ok)
    session = _Session({
        "select team_id from control.device_team_grants": (uuid4(),),
        "select ticket_id, state, lease_epoch, attempt_no from control.assignments":
            (uuid4(), "FAILED", 1, 1),
    })
    result = asyncio.run(claim_assignment(
        session, device_id=uuid4(), assignment_id=uuid4(), lease_epoch=1))
    assert result["code"] == 409


def test_ack_rejects_stale_epoch(monkeypatch) -> None:
    monkeypatch.setattr(dispatch_service, "evaluate_dispatch_gate", _gate_ok)
    session = _Session({
        "select team_id from control.device_team_grants": (uuid4(),),
        "from control.assignments where id = :a and team_id = :t and device_id = :d": None,
    })
    result = asyncio.run(ack_events(
        session, device_id=uuid4(), assignment_id=uuid4(), lease_epoch=1,
        events=[{"event_id": str(uuid4()), "sequence": 1, "type": "daemon.step"}],
    ))
    assert result["code"] == 409
    assert not any("insert into control.ticket_events" in sql for sql, _ in session.calls)
