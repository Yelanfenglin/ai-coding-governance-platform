"""A1a 审批：工单级审批请求与管理员裁决。

A0a 的审批是最小可用形态：请求/列表/裁决 + 审计；策略引擎（哪些动作必须审批）
后续接入，不在本表里硬编码。
"""

from __future__ import annotations

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session, set_tenant_context
from ..deps import AuthContext, require_team_role

ticket_router = APIRouter(
    prefix="/api/v1/teams/{team_id}/tickets/{ticket_id}/approvals",
    tags=["approvals"],
)
decide_router = APIRouter(
    prefix="/api/v1/teams/{team_id}/approvals", tags=["approvals"]
)


class ApprovalCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    action: str = Field(min_length=1, max_length=64)
    reason: str | None = Field(default=None, max_length=500)


class ApprovalDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    decision: Literal["approved", "rejected"]
    reason: str | None = Field(default=None, max_length=500)


def _stamp(value: object) -> str:
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


async def _audit(
    session: AsyncSession,
    *,
    team_id: UUID | str,
    user_id: UUID,
    action: str,
    resource_id: str,
    metadata: str,
) -> None:
    await session.execute(
        text(
            "insert into control.audit_events "
            "(scope, team_id, actor_user_id, action, resource_type, resource_id, result, metadata) "
            "values ('tenant', :t, :u, :a, 'approval', :id, 'allow', cast(:m as jsonb))"
        ),
        {"t": str(team_id), "u": str(user_id), "a": action, "id": resource_id, "m": metadata},
    )


@ticket_router.post("", status_code=status.HTTP_201_CREATED)
async def create_approval(
    team_id: UUID,
    ticket_id: UUID,
    body: ApprovalCreate,
    auth: AuthContext = Depends(require_team_role("member")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    await set_tenant_context(session, team_id, auth.user_id)
    ticket = (
        await session.execute(
            text("select id from control.tickets where id = :id and team_id = :t"),
            {"id": str(ticket_id), "t": str(team_id)},
        )
    ).first()
    if ticket is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="ticket not found")

    row = (
        await session.execute(
            text(
                "insert into control.approvals "
                "(team_id, ticket_id, requested_by, action, reason, expires_at) "
                "values (:t, :ticket, :u, :action, :reason, now() + interval '24 hours') "
                "returning id, status, created_at"
            ),
            {"t": str(team_id), "ticket": str(ticket_id), "u": str(auth.user_id),
             "action": body.action, "reason": body.reason},
        )
    ).first()
    await _audit(
        session, team_id=team_id, user_id=auth.user_id,
        action="approval.requested", resource_id=str(row[0]),
        metadata=f'{{"ticket_id": "{ticket_id}", "action": "{body.action}"}}',
    )
    await session.commit()
    return {"id": str(row[0]), "status": row[1], "created_at": _stamp(row[2])}


@ticket_router.get("")
async def list_approvals(
    team_id: UUID,
    ticket_id: UUID,
    auth: AuthContext = Depends(require_team_role("member")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    await set_tenant_context(session, team_id, auth.user_id)
    ticket = (
        await session.execute(
            text("select id from control.tickets where id = :id and team_id = :t"),
            {"id": str(ticket_id), "t": str(team_id)},
        )
    ).first()
    if ticket is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="ticket not found")
    rows = (
        await session.execute(
            text(
                "select id, action, reason, status, requested_by, decided_by, decided_at, created_at "
                "from control.approvals where team_id = :t and ticket_id = :ticket "
                "order by created_at desc"
            ),
            {"t": str(team_id), "ticket": str(ticket_id)},
        )
    ).all()
    return {
        "approvals": [
            {
                "id": str(r[0]), "action": r[1], "reason": r[2], "status": r[3],
                "requested_by": str(r[4]),
                "decided_by": str(r[5]) if r[5] else None,
                "decided_at": _stamp(r[6]) if r[6] else None,
                "created_at": _stamp(r[7]),
            }
            for r in rows
        ]
    }


@decide_router.post("/{approval_id}/decide")
async def decide_approval(
    team_id: UUID,
    approval_id: UUID,
    body: ApprovalDecision,
    auth: AuthContext = Depends(require_team_role("admin")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    await set_tenant_context(session, team_id, auth.user_id)
    row = (
        await session.execute(
            text(
                "update control.approvals "
                "set status = :decision, decided_by = :u, decided_at = now(), "
                "    reason = coalesce(:reason, reason) "
                "where id = :id and team_id = :t and status = 'pending' "
                "returning id, ticket_id, status"
            ),
            {"decision": body.decision, "u": str(auth.user_id), "reason": body.reason,
             "id": str(approval_id), "t": str(team_id)},
        )
    ).first()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="approval not found or already decided",
        )
    await _audit(
        session, team_id=team_id, user_id=auth.user_id,
        action=f"approval.{body.decision}", resource_id=str(approval_id),
        metadata=f'{{"ticket_id": "{row[1]}"}}',
    )
    await session.commit()
    return {"id": str(row[0]), "ticket_id": str(row[1]), "status": row[2]}
