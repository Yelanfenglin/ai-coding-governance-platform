"""A1b 管理台只读视图：设备、团队审批、团队审计。"""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session, set_tenant_context
from ..deps import AuthContext, require_team_role

router = APIRouter(prefix="/api/v1/teams/{team_id}", tags=["admin-views"])


def _stamp(value: object) -> str | None:
    if value is None:
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


@router.get("/devices")
async def list_devices(
    team_id: UUID,
    auth: AuthContext = Depends(require_team_role("member")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    await set_tenant_context(session, team_id, auth.user_id)
    rows = (
        await session.execute(
            text(
                "select d.id, d.machine_label, d.status, d.last_seen_at, g.granted_at "
                "from control.devices d "
                "join control.device_team_grants g on g.device_id = d.id "
                "where g.team_id = :t and g.status = 'active' "
                "order by g.granted_at desc"
            ),
            {"t": str(team_id)},
        )
    ).all()
    return {
        "devices": [
            {
                "id": str(r[0]), "machine_label": r[1], "status": r[2],
                "last_seen_at": _stamp(r[3]), "granted_at": _stamp(r[4]),
            }
            for r in rows
        ]
    }


@router.get("/approvals")
async def list_team_approvals(
    team_id: UUID,
    status_filter: str | None = Query(default=None, alias="status"),
    auth: AuthContext = Depends(require_team_role("member")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    await set_tenant_context(session, team_id, auth.user_id)
    sql = (
        "select id, ticket_id, action, reason, status, requested_by, decided_by, "
        "       decided_at, created_at from control.approvals where team_id = :t"
    )
    params: dict[str, object] = {"t": str(team_id)}
    if status_filter:
        sql += " and status = :s"
        params["s"] = status_filter
    sql += " order by created_at desc limit 100"
    rows = (await session.execute(text(sql), params)).all()
    return {
        "approvals": [
            {
                "id": str(r[0]), "ticket_id": str(r[1]), "action": r[2], "reason": r[3],
                "status": r[4], "requested_by": str(r[5]),
                "decided_by": str(r[6]) if r[6] else None,
                "decided_at": _stamp(r[7]), "created_at": _stamp(r[8]),
            }
            for r in rows
        ]
    }


@router.get("/audit")
async def list_team_audit(
    team_id: UUID,
    limit: int = Query(default=100, ge=1, le=200),
    auth: AuthContext = Depends(require_team_role("member")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    await set_tenant_context(session, team_id, auth.user_id)
    rows = (
        await session.execute(
            text(
                "select action, resource_type, resource_id, result, metadata, created_at "
                "from control.audit_events where team_id = :t "
                "order by created_at desc limit :n"
            ),
            {"t": str(team_id), "n": int(limit)},
        )
    ).all()
    return {
        "events": [
            {
                "action": r[0], "resource_type": r[1], "resource_id": str(r[2]),
                "result": r[3], "metadata": r[4], "created_at": _stamp(r[5]),
            }
            for r in rows
        ]
    }

@router.get("/usage")
async def team_usage(
    team_id: UUID,
    auth: AuthContext = Depends(require_team_role("member")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    await set_tenant_context(session, team_id, auth.user_id)
    row = (
        await session.execute(
            text(
                "select "
                " (select count(*) from control.tickets where team_id = :t) as tickets, "
                " (select count(*) from control.tickets "
                "  where team_id = :t and status = 'QUEUED') as queued, "
                " (select count(*) from control.tickets "
                "  where team_id = :t and status in ('DISPATCHING', 'CANCELLING')) as active_tickets, "
                " (select count(*) from control.assignments "
                "  where team_id = :t and state in ('CLAIMED', 'RUNNING')) as running, "
                " (select count(*) from control.approvals "
                "  where team_id = :t and status = 'pending') as pending_approvals, "
                " (select count(*) from control.devices d "
                "  join control.device_team_grants g on g.device_id = d.id "
                "  where g.team_id = :t and g.status = 'active') as devices, "
                " (select count(*) from control.artifacts "
                "  where team_id = :t and state = 'active') as artifacts"
            ),
            {"t": str(team_id)},
        )
    ).first()
    return {
        "tickets": int(row[0]), "queued": int(row[1]), "active_tickets": int(row[2]),
        "running": int(row[3]), "pending_approvals": int(row[4]),
        "devices": int(row[5]), "artifacts": int(row[6]),
    }