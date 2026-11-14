"""K3 投影处理函数：两个消费组各自的业务写入。

两个函数都在消费者的**同一事务**里被调用（与 `processed_events` 收件记录同生共死），
因此重复消息不会重复计数：

- `apply_ticket_stats` 做增量计数（可交换，不依赖消息到达顺序）；
- `apply_activity` 按 `event_id` 主键插入，重放天然幂等。

`event_date` 取信封里的 `occurred_at`（应用侧 UTC），不是消费时间；重放不改变统计日期。
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_UPSERT_STATS = text(
    """
insert into control_lab.ticket_event_stats
    (team_id, event_date, event_type, event_count, last_occurred_at, updated_at)
values (
    (:team)::uuid,
    (((:occurred)::timestamptz) at time zone 'utc')::date,
    :event_type,
    1,
    (:occurred)::timestamptz,
    now()
)
on conflict (team_id, event_date, event_type) do update
set event_count = control_lab.ticket_event_stats.event_count + 1,
    last_occurred_at = greatest(
        control_lab.ticket_event_stats.last_occurred_at, excluded.last_occurred_at),
    updated_at = now()
"""
)

_INSERT_ACTIVITY = text(
    """
insert into control_lab.ticket_activity
    (event_id, team_id, ticket_id, ticket_sequence, event_type, occurred_at, payload)
values (
    (:event_id)::uuid,
    (:team)::uuid,
    (:ticket)::uuid,
    :sequence,
    :event_type,
    (:occurred)::timestamptz,
    (:payload)::jsonb
)
on conflict (event_id) do nothing
"""
)


async def apply_ticket_stats(session: AsyncSession, envelope: dict[str, Any]) -> None:
    await session.execute(
        _UPSERT_STATS,
        {
            "team": envelope["team_id"],
            "occurred": envelope["occurred_at"],
            "event_type": envelope["event_type"],
        },
    )


async def apply_ticket_activity(session: AsyncSession, envelope: dict[str, Any]) -> None:
    await session.execute(
        _INSERT_ACTIVITY,
        {
            "event_id": envelope["event_id"],
            "team": envelope["team_id"],
            "ticket": envelope["aggregate_id"],
            "sequence": int(envelope["ticket_sequence"]),
            "event_type": envelope["event_type"],
            "occurred": envelope["occurred_at"],
            "payload": json.dumps(envelope.get("payload") or {}, sort_keys=True),
        },
    )
