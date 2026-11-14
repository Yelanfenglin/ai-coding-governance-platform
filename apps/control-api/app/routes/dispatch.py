from __future__ import annotations

import hashlib
import json
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session, set_tenant_context
from ..deps import AuthContext, require_team_role
from ..dispatch_gate import DispatchGateError, assert_dispatch_allowed
from ..dispatch_service import cancel_ticket as cancel_ticket_service
from ..dispatch_service import pending_offers, retry_assignment
from ..events import append_ticket_event, ensure_stream_cursor
from ..registry import registry

router = APIRouter(
    prefix="/api/v1/teams/{team_id}/tickets/{ticket_id}", tags=["dispatch"]
)

#: 与 dispatch_service.ACTIVE_STATES 保持一致；直接内联避免数组绑定方言差异。
_ACTIVE_STATES_SQL = "('OFFERED','CLAIMED','RUNNING','INTERRUPTED','RECONCILING')"
_TERMINAL = ("COMPLETED", "CANCELLED", "FAILED")


class DispatchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    device_id: UUID
    workspace_binding_id: UUID


async def _ensure_no_pending_approval(
    session: AsyncSession, *, team_id: UUID, ticket_id: UUID
) -> None:
    """A1a：存在待审批请求时阻断派工/重排；批准或驳回后放行。"""
    row = (
        await session.execute(
            text(
                "select 1 from control.approvals "
                "where team_id = :t and ticket_id = :id and status = 'pending' limit 1"
            ),
            {"t": str(team_id), "id": str(ticket_id)},
        )
    ).first()
    if row is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "approval_required",
                    "reason": "ticket has a pending approval"},
        )


class CancelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str | None = Field(default=None, max_length=500)


@router.post("/dispatch", status_code=status.HTTP_201_CREATED)
async def dispatch_ticket(
    team_id: UUID,
    ticket_id: UUID,
    body: DispatchRequest,
    response: Response,
    auth: AuthContext = Depends(require_team_role("admin")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    """派工入口：门禁 -> 复用活跃 assignment -> 域事件/offer command/ticket 状态同事务。

    - 门禁不通过返回 409 `dispatch_blocked`（reason 透传，便于对照 /health/ready）。
    - 同一 ticket 已有活跃 assignment 时直接复用，不新建 attempt、不递增 epoch。
    """
    await set_tenant_context(session, team_id, auth.user_id)
    await _ensure_no_pending_approval(session, team_id=team_id, ticket_id=ticket_id)
    try:
        await assert_dispatch_allowed(session)
    except DispatchGateError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "dispatch_blocked", "reason": exc.reason},
        ) from exc

    ticket = (
        await session.execute(
            text(
                "select status, prompt_storage, project_id from control.tickets "
                "where id = :id and team_id = :t"
            ),
            {"id": str(ticket_id), "t": str(team_id)},
        )
    ).first()
    if ticket is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="ticket not found")
    ticket_status, prompt_storage, project_id = str(ticket[0]), str(ticket[1]), ticket[2]
    if prompt_storage == "purged":
        raise HTTPException(status_code=status.HTTP_410_GONE, detail="prompt purged")
    if ticket_status in _TERMINAL:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail=f"ticket is {ticket_status}")

    active = (
        await session.execute(
            text(
                "select id, attempt_no, lease_epoch, state from control.assignments "
                "where team_id = :t and ticket_id = :id "
                f"  and state in {_ACTIVE_STATES_SQL} "
                "order by attempt_no desc limit 1"
            ),
            {"t": str(team_id), "id": str(ticket_id)},
        )
    ).first()
    if active is not None:
        response.status_code = status.HTTP_200_OK
        return {
            "assignment_id": str(active[0]), "attempt_no": int(active[1]),
            "lease_epoch": int(active[2]), "state": str(active[3]), "reused": True,
        }

    binding = (
        await session.execute(
            text(
                "select workspace_identity_hash from control.workspace_bindings "
                "where id = :w and device_id = :d and project_id = :p "
                "  and archived_at is null"
            ),
            {"w": str(body.workspace_binding_id), "d": str(body.device_id),
             "p": str(project_id)},
        )
    ).first()
    if binding is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="workspace binding not found for this device/project")

    # assignments_active_binding_uniq：同 device + workspace 只允许一个活跃 attempt。
    busy = (
        await session.execute(
            text(
                "select 1 from control.assignments "
                "where team_id = :t and device_id = :d and workspace_binding_id = :w "
                "  and ticket_id <> :ticket "
                f"  and state in {_ACTIVE_STATES_SQL} limit 1"
            ),
            {"t": str(team_id), "d": str(body.device_id),
             "w": str(body.workspace_binding_id), "ticket": str(ticket_id)},
        )
    ).first()
    if busy is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "device_workspace_busy",
                    "reason": "device already has an active assignment in this workspace"},
        )

    event_id = uuid4()
    await session.execute(
        text(
            "insert into control.domain_events "
            "(event_id, team_id, event_type, aggregate_type, aggregate_id, payload) "
            "values (:e, :t, 'ticket.dispatch_requested', 'ticket', :a, cast(:p as jsonb))"
        ),
        {
            "e": str(event_id), "t": str(team_id), "a": str(ticket_id),
            "p": json.dumps({"ticket_id": str(ticket_id), "device_id": str(body.device_id),
                             "workspace_binding_id": str(body.workspace_binding_id)}),
        },
    )
    counters = (
        await session.execute(
            text(
                "select coalesce(max(attempt_no), 0) + 1, "
                "       coalesce(max(lease_epoch), 0) + 1 "
                "from control.assignments where team_id = :t and ticket_id = :id"
            ),
            {"t": str(team_id), "id": str(ticket_id)},
        )
    ).first()
    attempt_no, lease_epoch = int(counters[0]), int(counters[1])

    assignment_id = uuid4()
    try:
        await session.execute(
            text(
                "insert into control.assignments "
                "(id, team_id, ticket_id, project_id, device_id, workspace_binding_id, "
                " workspace_identity_hash, attempt_no, state, lease_epoch) "
                "values (:id, :t, :ticket, :project, :device, :wb, :hash, :attempt, "
                "        'OFFERED', :epoch)"
            ),
            {
                "id": str(assignment_id), "t": str(team_id), "ticket": str(ticket_id),
                "project": str(project_id), "device": str(body.device_id),
                "wb": str(body.workspace_binding_id), "hash": str(binding[0]),
                "attempt": attempt_no, "epoch": lease_epoch,
            },
        )
    except IntegrityError as exc:  # 并发下仍可能撞 active partial unique
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "device_workspace_busy", "reason": "partial unique conflict"},
        ) from exc
    command_key = hashlib.sha256(f"{event_id}:offer".encode()).hexdigest()
    await session.execute(
        text(
            "insert into control.dispatch_commands "
            "(team_id, assignment_id, device_id, command_key, source_event_id, kind, state, "
            " expires_at) "
            "values (:t, :a, :d, :k, :e, 'offer', 'pending', now() + interval '5 minutes')"
        ),
        {
            "t": str(team_id), "a": str(assignment_id), "d": str(body.device_id),
            "k": command_key, "e": str(event_id),
        },
    )
    await session.execute(
        text(
            "update control.tickets set status = 'DISPATCHING', updated_at = now() "
            "where id = :id and team_id = :t and status in ('QUEUED', 'BLOCKED')"
        ),
        {"id": str(ticket_id), "t": str(team_id)},
    )
    await ensure_stream_cursor(session, ticket_id)
    sequence = await append_ticket_event(
        session,
        team_id=team_id,
        ticket_id=ticket_id,
        event_type="ticket.dispatched",
        payload={"assignment_id": str(assignment_id), "device_id": str(body.device_id),
                 "attempt_no": attempt_no, "command_key": command_key},
        assignment_id=assignment_id,
    )
    await session.commit()

    # 设备在线就立刻推；离线返回 delivered=false，靠 hello 时的重连补偿兜底。
    offer = next(
        (o for o in await pending_offers(session, device_id=body.device_id)
         if o["assignment_id"] == str(assignment_id)),
        None,
    )
    delivered = bool(offer) and await registry.send(str(body.device_id), offer)
    return {
        "assignment_id": str(assignment_id), "attempt_no": attempt_no,
        "lease_epoch": lease_epoch, "command_key": command_key,
        "ticket_sequence": sequence, "reused": False, "delivered": delivered,
    }


@router.post("/retry", status_code=status.HTTP_201_CREATED)
async def retry_ticket(
    team_id: UUID,
    ticket_id: UUID,
    auth: AuthContext = Depends(require_team_role("admin")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    """重排失败的 attempt：attempt_no+1、lease_epoch+1；effect unknown 拒绝。"""
    await set_tenant_context(session, team_id, auth.user_id)
    await _ensure_no_pending_approval(session, team_id=team_id, ticket_id=ticket_id)
    result = await retry_assignment(session, team_id=team_id, ticket_id=ticket_id)
    if not result.get("ok"):
        code = int(result.get("code") or 409)
        http_status = {
            404: status.HTTP_404_NOT_FOUND,
            410: status.HTTP_410_GONE,
        }.get(code, status.HTTP_409_CONFLICT)
        raise HTTPException(
            status_code=http_status,
            detail={"code": "retry_blocked", "reason": result.get("detail")},
        )
    # 与首次派工共用投递：在线设备立即收到 offer；离线由 hello 重连补偿兜底。
    offer = next(
        (o for o in await pending_offers(session, device_id=result["device_id"])
         if o["assignment_id"] == result["assignment_id"]),
        None,
    )
    result["delivered"] = bool(offer) and await registry.send(str(result["device_id"]), offer)
    return result


@router.post("/cancel")
async def cancel_ticket_endpoint(
    team_id: UUID,
    ticket_id: UUID,
    body: CancelRequest,
    auth: AuthContext = Depends(require_team_role("admin")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    """取消：未 claim 直接收口；在跑则发 cancel 命令并等 cancel_ack。"""
    await set_tenant_context(session, team_id, auth.user_id)
    result = await cancel_ticket_service(
        session, team_id=team_id, ticket_id=ticket_id, reason=body.reason or ""
    )
    if not result.get("ok"):
        code = int(result.get("code") or 409)
        http_status = {404: status.HTTP_404_NOT_FOUND,
                       410: status.HTTP_410_GONE}.get(code, status.HTTP_409_CONFLICT)
        raise HTTPException(
            status_code=http_status,
            detail={"code": "cancel_blocked", "reason": result.get("detail")},
        )
    # 在线就立即推 cancel.request；离线靠重连补偿（dispatch_commands 里仍有 pending 记录）。
    if result.get("command") == "cancel":
        frame = {
            "type": "cancel.request",
            "assignment_id": result["assignment_id"],
            "lease_epoch": result["lease_epoch"],
            "reason": body.reason or "",
        }
        result["delivered"] = await registry.send(str(result["device_id"]), frame)
    return result
