from __future__ import annotations

from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..crypto import PromptCipherError, encrypt_prompt
from ..crypto import prompt_hash as digest_prompt
from ..db import get_session, set_tenant_context
from ..deps import AuthContext, require_team_role
from ..events import (
    DISPATCH_STATES,
    append_ticket_event,
    ensure_stream_cursor,
    is_valid_transition,
)
from ..settings import settings

list_router = APIRouter(
    prefix="/api/v1/teams/{team_id}/projects/{project_id}/tickets",
    tags=["tickets"],
)
item_router = APIRouter(prefix="/api/v1/teams/{team_id}/tickets", tags=["tickets"])


class TicketCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    conversation_id: UUID
    idempotency_key: str = Field(min_length=1, max_length=200)
    request_hash: str = Field(min_length=1, max_length=200)
    policy_version: str = Field(min_length=1, max_length=64)
    mode: Literal["inline", "artifact"] = "inline"
    prompt: str | None = Field(default=None, max_length=200_000)
    prompt_artifact_ref: UUID | None = None
    prompt_hash: str | None = Field(default=None, max_length=128)
    prompt_class: Literal["internal", "sensitive", "secret"] = "sensitive"


class TransitionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    to: str = Field(min_length=1, max_length=32)
    reason: str | None = Field(default=None, max_length=500)


def _stamp(value: object) -> str:
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


@list_router.post("", status_code=status.HTTP_201_CREATED)
async def create_ticket(
    team_id: UUID,
    project_id: UUID,
    body: TicketCreate,
    response: Response,
    auth: AuthContext = Depends(require_team_role("member")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    """建票：Prompt 三态的 inline / artifact 两条路径 + 幂等键 + 首事件。

    inline 用 AES-GCM 加密，密钥缺失时 fail-closed（503，不回退明文）；
    artifact 要求工件已 active，staging 工件不允许用于建票。
    工单、cursor 行、ticket.created 事件都在同一事务提交。
    """
    await set_tenant_context(session, team_id, auth.user_id)

    existing = (
        await session.execute(
            text(
                "select id, request_hash from control.tickets "
                "where team_id = :t and owner_id = :u and idempotency_key = :k"
            ),
            {"t": str(team_id), "u": str(auth.user_id), "k": body.idempotency_key},
        )
    ).first()
    if existing is not None:
        if str(existing[1]) != body.request_hash:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                                detail="idempotency key reused with a different request")
        response.status_code = status.HTTP_200_OK
        return {"id": str(existing[0]), "idempotent": True}

    conversation = (
        await session.execute(
            text(
                "select id from control.conversations "
                "where id = :c and project_id = :p and team_id = :t"
            ),
            {"c": str(body.conversation_id), "p": str(project_id), "t": str(team_id)},
        )
    ).first()
    if conversation is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="conversation not found in this project/team")

    ciphertext: bytes | None = None
    nonce: bytes | None = None
    key_version: int | None = None
    artifact_ref: UUID | None = None
    if body.mode == "inline":
        if not body.prompt:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                                detail="prompt is required for inline mode")
        try:
            ciphertext, nonce, key_version = encrypt_prompt(body.prompt)
        except PromptCipherError as exc:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                                detail="prompt encryption unavailable") from exc
        p_hash = digest_prompt(body.prompt)
        storage = "inline"
    else:
        if body.prompt_artifact_ref is None or not body.prompt_hash:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                                detail="prompt_artifact_ref and prompt_hash are required")
        artifact = (
            await session.execute(
                text("select state from control.artifacts where id = :a and team_id = :t"),
                {"a": str(body.prompt_artifact_ref), "t": str(team_id)},
            )
        ).first()
        if artifact is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="artifact not found")
        if str(artifact[0]) != "active":
            raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                                detail="prompt artifact is not active")
        artifact_ref = body.prompt_artifact_ref
        p_hash = body.prompt_hash
        storage = "artifact"

    ticket_id = uuid4()
    await session.execute(
        text(
            "insert into control.tickets "
            "(id, team_id, project_id, conversation_id, owner_id, status, "
            " prompt_storage, prompt_ciphertext, prompt_nonce, prompt_key_version, "
            " prompt_artifact_ref, prompt_hash, prompt_expires_at, prompt_class, "
            " policy_version, idempotency_key, request_hash) "
            "values (:id, :t, :p, :c, :u, 'QUEUED', "
            "        :storage, :ct, :nonce, :kver, :ref, :hash, "
            "        now() + make_interval(days => :abs_days), :class, :policy, :idem, :req)"
        ),
        {
            "id": str(ticket_id), "t": str(team_id), "p": str(project_id),
            "c": str(body.conversation_id), "u": str(auth.user_id),
            "storage": storage, "ct": ciphertext, "nonce": nonce, "kver": key_version,
            "ref": str(artifact_ref) if artifact_ref else None, "hash": p_hash,
            "class": body.prompt_class, "policy": body.policy_version,
            "idem": body.idempotency_key, "req": body.request_hash,
            "abs_days": settings.prompt_absolute_retention_days,
        },
    )
    await ensure_stream_cursor(session, ticket_id)
    sequence = await append_ticket_event(
        session, team_id=team_id, ticket_id=ticket_id, event_type="ticket.created",
        payload={"project_id": str(project_id), "prompt_storage": storage},
    )
    await session.commit()
    return {
        "id": str(ticket_id), "status": "QUEUED", "prompt_storage": storage,
        "prompt_hash": p_hash, "ticket_sequence": sequence, "idempotent": False,
    }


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
                "select id, status, prompt_storage, prompt_hash, idempotency_key, "
                "       created_at, auto_created "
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
                "auto_created": r[6],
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
                "       created_at, updated_at, auto_created "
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
        "auto_created": row[11],
        "events": [
            {
                "ticket_sequence": int(e[0]), "type": e[1],
                "payload": e[2], "emitted_at": _stamp(e[3]),
            }
            for e in events
        ],
    }


@item_router.get("/{ticket_id}/audit")
async def ticket_audit(
    team_id: UUID,
    ticket_id: UUID,
    auth: AuthContext = Depends(require_team_role("member")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    """工单时间线：ticket_events 与 audit_events 合并按时间排序。

    ticket_events 带服务端序号（ticket_sequence），是事件真相；
    audit_events 是操作审计，两者共用一个时间轴便于展示。
    """
    await set_tenant_context(session, team_id, auth.user_id)
    ticket = (
        await session.execute(
            text("select id from control.tickets where id = :id and team_id = :t"),
            {"id": str(ticket_id), "t": str(team_id)},
        )
    ).first()
    if ticket is None:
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
    audits = (
        await session.execute(
            text(
                "select action, resource_type, resource_id, metadata, result, created_at "
                "from control.audit_events "
                "where team_id = :t and resource_id = :id order by created_at"
            ),
            {"t": str(team_id), "id": str(ticket_id)},
        )
    ).all()

    timeline: list[dict[str, object]] = [
        {
            "source": "ticket_event",
            "sequence": int(row[0]),
            "type": row[1],
            "payload": row[2],
            "at": _stamp(row[3]),
        }
        for row in events
    ]
    timeline.extend(
        {
            "source": "audit_event",
            "sequence": None,
            "type": row[0],
            "payload": row[3],
            "result": row[4],
            "at": _stamp(row[5]),
            "resource_type": row[1],
            "resource_id": str(row[2]),
        }
        for row in audits
    )
    timeline.sort(key=lambda entry: str(entry["at"]))
    return {"ticket_id": str(ticket_id), "timeline": timeline}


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
                "select status, prompt_storage, prompt_artifact_ref from control.tickets "
                "where id = :id and team_id = :t"
            ),
            {"id": str(ticket_id), "t": str(team_id)},
        )
    ).first()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="ticket not found")
    current, storage = str(row[0]), str(row[1])
    artifact_ref = row[2] if len(row) > 2 else None
    target = body.to.upper()

    if storage == "purged" and target in DISPATCH_STATES:
        raise HTTPException(status_code=status.HTTP_410_GONE, detail="prompt purged")
    # staging 工件不可派工（§3.1）：即便建票时被挡住，历史数据也要在这里挡一次。
    if storage == "artifact" and artifact_ref is not None and target in DISPATCH_STATES:
        artifact_state = (
            await session.execute(
                text("select state from control.artifacts where id = :a and team_id = :t"),
                {"a": str(artifact_ref), "t": str(team_id)},
            )
        ).scalar()
        if artifact_state != "active":
            raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                                detail="prompt artifact is not active")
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
