"""K3 投影：统计增量计数与活动流水的 SQL/参数（纯 fake）。"""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import uuid4

from app.kafka.contracts import build_envelope
from app.kafka.projections import apply_ticket_activity, apply_ticket_stats


class _Session:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def execute(self, statement: Any, params: Any = None):
        self.calls.append((str(statement), dict(params or {})))
        return None


def _envelope(**overrides: Any) -> dict[str, Any]:
    envelope = build_envelope(
        team_id=uuid4(), ticket_id=uuid4(), ticket_sequence=7,
        event_type="ticket.dispatched",
        payload={"assignment_id": str(uuid4()), "lease_epoch": 2},
    )
    envelope.update(overrides)
    return envelope


def test_stats_upsert_counts_and_uses_utc_event_date() -> None:
    session = _Session()
    envelope = _envelope()
    asyncio.run(apply_ticket_stats(session, envelope))

    sql, params = session.calls[0]
    assert "insert into control_lab.ticket_event_stats" in sql
    # 增量计数而不是覆盖；同日同类型累加
    assert "event_count + 1" in sql
    assert "on conflict (team_id, event_date, event_type) do update" in sql
    # event_date 来自消息里的 occurred_at（UTC），不是消费时间
    assert "at time zone 'utc'" in sql
    assert params == {
        "team": envelope["team_id"],
        "occurred": envelope["occurred_at"],
        "event_type": envelope["event_type"],
    }


def test_activity_insert_is_idempotent_by_event_id() -> None:
    session = _Session()
    envelope = _envelope()
    asyncio.run(apply_ticket_activity(session, envelope))

    sql, params = session.calls[0]
    assert "insert into control_lab.ticket_activity" in sql
    assert "on conflict (event_id) do nothing" in sql
    assert params["event_id"] == envelope["event_id"]
    assert params["team"] == envelope["team_id"]
    assert params["ticket"] == envelope["aggregate_id"]
    assert params["sequence"] == 7
    # 只落白名单 payload，且是稳定 JSON
    assert params["payload"] == (
        '{"assignment_id": "' + envelope["payload"]["assignment_id"]
        + '", "lease_epoch": 2}'
    )
