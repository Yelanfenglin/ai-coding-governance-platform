"""D5-4 第二批：cancel（测试先行）。

覆盖：
1. 终态 ticket 不能取消；
2. QUEUED 且无活跃 attempt → ticket 直接 CANCELLED；
3. OFFERED（设备还没 claim）→ assignment + ticket 一起 CANCELLED，不需要 cancel 命令；
4. CLAIMED/RUNNING → 发 cancel 命令，ticket 进 CANCELLING 等 ack；
5. cancel 与 claim 并发时 CAS 失败 → 409；
6. cancel_ack 把 CANCELLING 收口成 CANCELLED。
"""

from __future__ import annotations

import asyncio
from uuid import uuid4

from app.dispatch_service import cancel_ack, cancel_ticket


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


def _cancel(session: _Session) -> dict[str, object]:
    return asyncio.run(cancel_ticket(session, team_id=uuid4(), ticket_id=uuid4(),
                                     reason="user requested"))


def test_terminal_ticket_cannot_be_cancelled() -> None:
    session = _Session({
        "select status, prompt_storage from control.tickets": ("COMPLETED", "inline"),
    })
    assert _cancel(session)["code"] == 409
    assert not any("dispatch_commands" in sql for sql, _ in session.calls)


def test_queued_ticket_without_assignment_is_cancelled_directly() -> None:
    session = _Session({
        "select status, prompt_storage from control.tickets": ("QUEUED", "inline"),
    })
    result = _cancel(session)
    assert result["ok"] is True and result["cancelled"] is True
    assert result["command"] is None
    assert any("set status = 'CANCELLED'" in sql for sql, _ in session.calls)
    assert any("insert into control.ticket_events" in sql for sql, _ in session.calls)


def test_offered_assignment_cancels_without_command() -> None:
    assignment = uuid4()
    session = _Session({
        "select status, prompt_storage from control.tickets": ("DISPATCHING", "inline"),
        "from control.assignments where team_id = :t and ticket_id = :ticket":
            (assignment, "OFFERED", 1, uuid4()),
        "update control.assignments set state = 'CANCELLED'": (assignment,),
    })
    result = _cancel(session)
    assert result["cancelled"] is True and result["command"] is None
    assert any("set status = 'CANCELLED'" in sql for sql, _ in session.calls)


def test_claimed_assignment_emits_cancel_command_and_waits_for_ack() -> None:
    assignment = uuid4()
    session = _Session({
        "select status, prompt_storage from control.tickets": ("RUNNING", "inline"),
        "from control.assignments where team_id = :t and ticket_id = :ticket":
            (assignment, "RUNNING", 2, uuid4()),
        "update control.assignments set state = 'INTERRUPTED'": (assignment,),
    })
    result = _cancel(session)
    assert result["cancelled"] is False and result["command"] == "cancel"
    assert result["ticket_status"] == "CANCELLING"
    insert = next(params for sql, params in session.calls
                  if "insert into control.dispatch_commands" in sql)
    assert insert["kind"] == "cancel"


def test_cancel_losing_to_claim_is_409() -> None:
    session = _Session({
        "select status, prompt_storage from control.tickets": ("DISPATCHING", "inline"),
        "from control.assignments where team_id = :t and ticket_id = :ticket":
            (uuid4(), "OFFERED", 1, uuid4()),
        "update control.assignments set state = 'CANCELLED'": None,
    })
    assert _cancel(session)["code"] == 409


def test_cancel_ack_finalises_assignment_and_ticket() -> None:
    assignment = uuid4()
    session = _Session({
        "select team_id from control.device_team_grants": (uuid4(),),
        "select ticket_id, state, lease_epoch from control.assignments":
            (uuid4(), "RUNNING", 2),
        "update control.assignments set state = 'CANCELLED'": (assignment,),
    })
    result = asyncio.run(cancel_ack(session, device_id=uuid4(),
                                    assignment_id=assignment, lease_epoch=2))
    assert result["ok"] is True
    assert any("set status = 'CANCELLED'" in sql for sql, _ in session.calls)
    assert any("update control.dispatch_commands set state = 'acked'" in sql
               for sql, _ in session.calls)


def test_second_cancel_while_interrupted_does_not_release_workspace() -> None:
    """P1-3 回归：daemon 未确认停止前，重复取消不得把 assignment 置 CANCELLED。"""
    session = _Session({
        "select status, prompt_storage from control.tickets": ("CANCELLING", "inline"),
        "from control.assignments": (uuid4(), "INTERRUPTED", 2, uuid4()),
    })
    result = _cancel(session)
    assert result["ok"] is True and result["cancelled"] is False
    assert result["ticket_status"] == "CANCELLING"
    assert any("insert into control.dispatch_commands" in sql for sql, _ in session.calls)
    assert not any("set state = 'CANCELLED'" in sql for sql, _ in session.calls)


def test_repeat_cancel_reuses_existing_command() -> None:
    """已有 pending cancel 命令时不重复新增，仅保持等待。"""
    session = _Session({
        "select status, prompt_storage from control.tickets": ("CANCELLING", "inline"),
        "from control.assignments": (uuid4(), "INTERRUPTED", 2, uuid4()),
        "from control.dispatch_commands": (1,),
    })
    result = _cancel(session)
    assert result["cancelled"] is False
    assert not any("insert into control.dispatch_commands" in sql for sql, _ in session.calls)
    assert not any("set state = 'CANCELLED'" in sql for sql, _ in session.calls)
