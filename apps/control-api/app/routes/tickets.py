from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session, set_tenant_context
from ..deps import AuthContext, require_team_role
from ..events import (
    DISPATCH_STATES,
    append_ticket_event,
    ensure_stream_cursor,
    is_valid_transition,
)

list_router = APIRouter(
    prefix="/api/v1/teams/{team_id}/projects/{project_id}/tickets",
    tags=["tickets"],
)
item_router = APIRouter(prefix="/api/v1/teams/{team_id}/tickets", tags=["tickets"])


class TransitionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    to: str = Field(min_length=1, max_length=32)
    reason: str | None = Field(default=None, max_length=500)


def _stamp(value: object) -> str:
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


@list_router.get("")
async def list_tickets(
    team_id: UUID,
    project_id: UUID,
    auth: AuthContext = Depends(require_team_role("member")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    await set_tenant_context(session, team_id, auth.user_id)
    rows = (
        await session.execute(
            text(
                "select id, status, prompt_storage, prompt_hash, idempotency_key, created_at "
                "from control.tickets where team_id = :t and project_id = :p "
                "order by created_at desc"
            ),
            {"t": str(team_id), "p": str(project_id)},
        )
    ).all()
    return {
        "tickets": [
            {
                "id": str(r[0]), "status": r[1], "prompt_storage": r[2],
                "prompt_hash": r[3], "idempotency_key": r[4], "created_at": _stamp(r[5]),
            }
            for r in rows
        ]
    }


@item_router.get("/{ticket_id}")
async def get_ticket(
    team_id: UUID,
    ticket_id: UUID,
    auth: AuthContext = Depends(require_team_role("member")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    """tickets / ticket_events 都有 FORCE RLS，仍显式带 team_id 做双保险。"""
    await set_tenant_context(session, team_id, auth.user_id)
    row = (
        await session.execute(
            text(
                "select id, project_id, conversation_id, status, prompt_storage, "
                "       prompt_expires_at, prompt_purged_at, idempotency_key, request_hash, "
                "       created_at, updated_at "
                "from control.tickets where id = :id and team_id = :t"
            ),
            {"id": str(ticket_id), "t": str(team_id)},
        )
    ).first()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="ticket not found")
    events = (
        await session.execute(
            text(
                "select ticket_sequence, type, payload, emitted_at "
                "from control.ticket_events where ticket_id = :id and team_id = :t "
                "order by ticket_sequence"
            ),
            {"id": str(ticket_id), "t": str(team_id)},
        )
    ).all()
    return {
        "id": str(row[0]),
        "project_id": str(row[1]),
        "conversation_id": str(row[2]),
        "status": row[3],
        "prompt_storage": row[4],
        "prompt_expires_at": _stamp(row[5]),
        "prompt_purged_at": _stamp(row[6]) if row[6] else None,
        "idempotency_key": row[7],
        "request_hash": row[8],
        "created_at": _stamp(row[9]),
        "updated_at": _stamp(row[10]),
        "events": [
            {
                "ticket_sequence": int(e[0]), "type": e[1],
                "payload": e[2], "emitted_at": _stamp(e[3]),
            }
            for e in events
        ],
    }


@item_router.post("/{ticket_id}/transitions")
async def transition_ticket(
    team_id: UUID,
    ticket_id: UUID,
    body: TransitionRequest,
    auth: AuthContext = Depends(require_team_role("member")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    """CAS 状态转换：非法流转 409、purged 派工 410，成功后追加有序事件。"""
    await set_tenant_context(session, team_id, auth.user_id)
    row = (
        await session.execute(
            text(
                "select status, prompt_storage from control.tickets "
                "where id = :id and team_id = :t"
            ),
            {"id": str(ticket_id), "t": str(team_id)},
        )
    ).first()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="ticket not found")
    current, storage = str(row[0]), str(row[1])
    target = body.to.upper()

    if storage == "purged" and target in DISPATCH_STATES:
        raise HTTPException(status_code=status.HTTP_410_GONE, detail="prompt purged")
    if not is_valid_transition(current, target):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="illegal transition")

    changed = (
        await session.execute(
            text(
                "update control.tickets set status = :to, updated_at = now() "
                "where id = :id and team_id = :t and status = :from returning id"
            ),
            {"to": target, "id": str(ticket_id), "t": str(team_id), "from": current},
        )
    ).first()
    if changed is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="state changed concurrently")

    # 幂等兜底：历史工单若缺 cursor 行，这里补上；正常路径工单创建时已插入。
    await ensure_stream_cursor(session, ticket_id)
    sequence = await append_ticket_event(
        session,
        team_id=team_id,
        ticket_id=ticket_id,
        event_type="ticket.status_changed",
        payload={"from": current, "to": target, "reason": body.reason},
    )
    await session.commit()
    return {
        "id": str(ticket_id), "from": current, "to": target, "ticket_sequence": sequence,
    }
