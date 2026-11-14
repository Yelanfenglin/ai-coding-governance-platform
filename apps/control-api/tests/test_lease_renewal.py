"""P2-7 回归：心跳续执行租约（固定 1 小时租约会让长任务被误判失联）。"""

from __future__ import annotations

import asyncio
from uuid import uuid4

from app.dispatch_service import renew_execution_leases


class _Result:
    rowcount = 2


class _Session:
    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []

    async def execute(self, statement: object, params: object = None) -> _Result:
        self.calls.append((str(statement), params))
        return _Result()

    async def commit(self) -> None:
        self.calls.append(("commit", None))


def test_renew_execution_leases_extends_only_active() -> None:
    session = _Session()
    device = uuid4()
    renewed = asyncio.run(
        renew_execution_leases(session, device_id=device, ttl_seconds=600)
    )
    assert renewed == 2
    sql, params = session.calls[0]
    assert "lease_kind = 'execution'" in sql
    # 不 join RLS 保护的 assignments，按 owner(=device_id) 续租。
    assert "from control.assignments" not in sql
    assert "owner = :d" in sql
    assert params == {"ttl": 600, "d": str(device)}
    assert any(call[0] == "commit" for call in session.calls)
