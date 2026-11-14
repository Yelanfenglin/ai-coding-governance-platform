"""D5-4 第二批：租约过期对账（测试先行）。"""

from __future__ import annotations

import asyncio
from uuid import uuid4

from app.reconcile import reconcile_expired_leases, reconcile_expired_offers


class _Result:
    def __init__(self, rows: list[object] | None = None, row: object = None) -> None:
        self._rows = rows or []
        self._row = row

    def all(self) -> list[object]:
        return self._rows

    def first(self) -> object:
        return self._row


class _Session:
    def __init__(self, rows: list[tuple]) -> None:
        self.calls: list[tuple[str, object]] = []
        self.rows = rows

    async def execute(self, statement: object, params: object = None) -> _Result:
        sql = str(statement)
        self.calls.append((sql, params))
        if "from control.assignment_leases l" in sql:
            return _Result(rows=self.rows)
        if "returning next_sequence - 1" in sql:
            return _Result(row=(1,))
        if "update control.assignments set state = 'INTERRUPTED'" in sql:
            return _Result(row=(1,))
        return _Result()

    async def commit(self) -> None:
        self.calls.append(("commit", None))


def test_expired_lease_interrupts_assignment_and_ticket() -> None:
    session = _Session([(uuid4(), uuid4(), uuid4())])
    stats = asyncio.run(reconcile_expired_leases(session))
    assert stats == {"scanned": 1, "interrupted": 1}
    sqls = [sql for sql, _ in session.calls]
    assert any("update control.assignments set state = 'INTERRUPTED'" in s for s in sqls)
    assert any("update control.tickets set status = 'INTERRUPTED'" in s for s in sqls)
    assert any("delete from control.assignment_leases" in s for s in sqls)
    assert any("insert into control.ticket_events" in s for s in sqls)
    assert session.calls[-1][0] == "commit"


def test_no_expired_lease_is_noop() -> None:
    session = _Session([])
    stats = asyncio.run(reconcile_expired_leases(session))
    assert stats == {"scanned": 0, "interrupted": 0}
    assert session.calls[-1][0] == "commit"


def test_reconcile_is_idempotent_on_repeat() -> None:
    session = _Session([])
    assert asyncio.run(reconcile_expired_leases(session))["interrupted"] == 0
    assert asyncio.run(reconcile_expired_leases(session))["interrupted"] == 0


class _OfferSession:
    def __init__(self, rows: list[tuple]) -> None:
        self.calls: list[tuple[str, object]] = []
        self.rows = rows

    async def execute(self, statement: object, params: object = None) -> _Result:
        sql = str(statement)
        self.calls.append((sql, params))
        if "from control.dispatch_commands c" in sql and "kind = 'offer'" in sql:
            return _Result(rows=self.rows)
        if "update control.assignments set state = 'CANCELLED'" in sql:
            return _Result(row=(1,))
        if "returning next_sequence - 1" in sql:
            return _Result(row=(1,))
        return _Result()

    async def commit(self) -> None:
        self.calls.append(("commit", None))


def test_expired_offer_releases_workspace() -> None:
    """P2 补：未领取且 offer 过期的 OFFERED assignment 必须被回收，释放工作区。"""
    session = _OfferSession([(uuid4(), uuid4(), uuid4())])
    stats = asyncio.run(reconcile_expired_offers(session))
    assert stats == {"scanned": 1, "expired": 1}
    sqls = [sql for sql, _ in session.calls]
    assert any("update control.assignments set state = 'CANCELLED'" in s for s in sqls)
    assert any("update control.tickets set status = 'CANCELLED'" in s for s in sqls)
    assert any("set state = 'expired'" in s for s in sqls)
    assert any("insert into control.ticket_events" in s for s in sqls)
    assert session.calls[-1][0] == "commit"


def test_no_expired_offer_is_noop() -> None:
    session = _OfferSession([])
    assert asyncio.run(reconcile_expired_offers(session)) == {"scanned": 0, "expired": 0}
