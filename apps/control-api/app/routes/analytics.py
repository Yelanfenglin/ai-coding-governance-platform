"""K3 查询 API：Kafka 消费者投影的只读入口。

两张 `control_lab` 投影表没有启用 RLS（沿用 approvals/projects 的应用层过滤方式），
所以这里**显式**带 `team_id` 过滤；跨团队访问返回空集而不是别人的数据（有负测守护）。
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session, set_tenant_context
from ..deps import AuthContext, require_team_role

router = APIRouter(prefix="/api/v1/teams/{team_id}", tags=["analytics"])


def _stamp(value: object) -> str | None:
    if value is None:
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


@router.get("/event-stats")
async def event_stats(
    team_id: UUID,
    from_date: date | None = Query(default=None, alias="from"),
    to_date: date | None = Query(default=None, alias="to"),
    event_type: str | None = Query(default=None, max_length=64),
    auth: AuthContext = Depends(require_team_role("member")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    await set_tenant_context(session, team_id, auth.user_id)
    today = datetime.now(UTC).date()
    start = from_date or today - timedelta(days=7)
    end = to_date or today
    rows = (
        await session.execute(
            text(
                "select event_date, event_type, event_count, last_occurred_at "
                "from control_lab.ticket_event_stats "
                "where team_id = :t and event_date between :f and :to "
                "  and ((:et)::text is null or event_type = (:et)::text) "
                "order by event_date desc, event_type"
            ),
            {"t": str(team_id), "f": start, "to": end, "et": event_type},
        )
    ).all()
    return {
        "from": start.isoformat(),
        "to": end.isoformat(),
        "stats": [
            {
                "event_date": r[0].isoformat(),
                "event_type": r[1],
                "event_count": int(r[2]),
                "last_occurred_at": _stamp(r[3]),
            }
            for r in rows
        ],
    }


@router.get("/activity")
async def activity(
    team_id: UUID,
    ticket_id: UUID | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    auth: AuthContext = Depends(require_team_role("member")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    await set_tenant_context(session, team_id, auth.user_id)
    rows = (
        await session.execute(
            text(
                "select event_id, ticket_id, ticket_sequence, event_type, occurred_at, payload "
                "from control_lab.ticket_activity "
                "where team_id = :t "
                "  and ((:ticket)::uuid is null or ticket_id = (:ticket)::uuid) "
                "order by occurred_at desc, event_id desc "
                "limit :limit"
            ),
            {"t": str(team_id), "ticket": None if ticket_id is None else str(ticket_id),
             "limit": int(limit)},
        )
    ).all()
    return {
        "activity": [
            {
                "event_id": str(r[0]),
                "ticket_id": str(r[1]),
                "ticket_sequence": int(r[2]),
                "event_type": r[3],
                "occurred_at": _stamp(r[4]),
                "payload": r[5],
            }
            for r in rows
        ]
    }
