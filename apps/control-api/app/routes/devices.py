from __future__ import annotations

import secrets
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session, set_tenant_context
from ..deps import AuthContext, require_team_role
from ..security import token_hash
from ..settings import settings

router = APIRouter(prefix="/api/v1/teams/{team_id}/devices", tags=["devices"])
pair_router = APIRouter(prefix="/api/v1/devices", tags=["devices"])


def _stamp(value: object) -> str:
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


class PairingCodeCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ttl_minutes: int | None = Field(default=None, ge=1, le=60)


class PairDevice(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    code: str = Field(min_length=16, max_length=200)
    machine_label: str = Field(min_length=1, max_length=200)
    public_key: str = Field(min_length=1, max_length=2000)


class WorkspaceBindingCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    project_id: UUID
    workspace_ref: str = Field(min_length=1, max_length=200)
    workspace_identity_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


@router.post("/{device_id}/workspace-bindings", status_code=status.HTTP_201_CREATED)
async def bind_workspace(
    team_id: UUID, device_id: UUID, body: WorkspaceBindingCreate, response: Response,
    auth: AuthContext = Depends(require_team_role("admin")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    """Register the host-computed identity; changing an existing binding requires retirement."""
    await set_tenant_context(session, team_id, auth.user_id)
    params = {"t": str(team_id), "d": str(device_id), "p": str(body.project_id),
              "ref": body.workspace_ref, "hash": body.workspace_identity_hash}
    allowed = (await session.execute(text(
        "select 1 from control.projects p "
        "join control.device_team_grants g on g.team_id=p.team_id "
        "join control.devices d on d.id=g.device_id "
        "where p.id=:p and p.team_id=:t and p.archived_at is null "
        "and d.id=:d and d.status='active' and g.status='active'"), params)).first()
    if allowed is None:
        raise HTTPException(status_code=404, detail="active device/project not found in this team")
    row = (await session.execute(text(
        "insert into control.workspace_bindings(device_id,project_id,workspace_ref,workspace_identity_hash) "
        "values (:d,:p,:ref,:hash) on conflict do nothing returning id"), params)).first()
    if row is None:
        row = (await session.execute(text(
            "select id from control.workspace_bindings where device_id=:d and project_id=:p "
            "and workspace_identity_hash=:hash and archived_at is null"), params)).first()
        if row is None:
            raise HTTPException(status_code=409, detail="workspace binding conflicts with an active binding")
        response.status_code = status.HTTP_200_OK
    await session.commit()
    return {"id": str(row[0]), "device_id": str(device_id), "project_id": str(body.project_id),
            "workspace_identity_hash": body.workspace_identity_hash}


@router.post("/pairing-codes", status_code=status.HTTP_201_CREATED)
async def create_pairing_code(
    team_id: UUID,
    body: PairingCodeCreate,
    auth: AuthContext = Depends(require_team_role("admin")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    """生成一次性配对码：只存 sha256，明文仅在本响应出现一次。"""
    await set_tenant_context(session, team_id, auth.user_id)
    code = secrets.token_urlsafe(32)
    ttl = body.ttl_minutes or settings.pairing_code_ttl_minutes
    row = (
        await session.execute(
            text(
                "insert into control.pairing_codes (team_id, created_by, code_hash, expires_at) "
                "values (:t, :u, :h, now() + make_interval(mins => :ttl)) "
                "returning id, expires_at"
            ),
            {"t": str(team_id), "u": str(auth.user_id), "h": token_hash(code), "ttl": ttl},
        )
    ).first()
    await session.commit()
    return {"id": str(row[0]), "code": code, "expires_at": _stamp(row[1]), "ttl_minutes": ttl}


@pair_router.post("/pair", status_code=status.HTTP_201_CREATED)
async def pair_device(
    body: PairDevice,
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    """未认证配对：凭一次性码换设备 + 凭据。

    码的消费是 CAS（`consumed_at is null`），并发下只有一个请求能成功；
    设备、凭据、团队授权与码的消费标记在同一事务提交。
    """
    row = (
        await session.execute(
            text(
                "select id, team_id, created_by from control.pairing_codes "
                "where code_hash = :h and consumed_at is null and expires_at > now()"
            ),
            {"h": token_hash(body.code)},
        )
    ).first()
    if row is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                            detail="invalid or expired pairing code")
    code_id, team_id, created_by = row[0], row[1], row[2]

    consumed = (
        await session.execute(
            text(
                "update control.pairing_codes set consumed_at = now() "
                "where id = :id and consumed_at is null returning id"
            ),
            {"id": str(code_id)},
        )
    ).first()
    if consumed is None:  # 另一个请求先消费了
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                            detail="invalid or expired pairing code")

    device_id = uuid4()
    credential = secrets.token_urlsafe(32)
    await session.execute(
        text(
            "insert into control.devices (id, owner_id, machine_label, public_key) "
            "values (:id, :owner, :label, :pk)"
        ),
        {"id": str(device_id), "owner": str(created_by),
         "label": body.machine_label, "pk": body.public_key},
    )
    await session.execute(
        text(
            "insert into control.device_credentials (device_id, credential_hash) "
            "values (:d, :h)"
        ),
        {"d": str(device_id), "h": token_hash(credential)},
    )
    await session.execute(
        text(
            "insert into control.device_team_grants (team_id, device_id, granted_by) "
            "values (:t, :d, :u)"
        ),
        {"t": str(team_id), "d": str(device_id), "u": str(created_by)},
    )
    await session.execute(
        text("update control.pairing_codes set consumed_by_device_id = :d where id = :id"),
        {"d": str(device_id), "id": str(code_id)},
    )
    await session.commit()
    return {"device_id": str(device_id), "team_id": str(team_id), "credential": credential}


@router.delete("/{device_id}")
async def revoke_device(
    team_id: UUID,
    device_id: UUID,
    auth: AuthContext = Depends(require_team_role("admin")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    """撤销设备：设备、团队授权、未过期凭据一起失效；非本团队一律 404。"""
    await set_tenant_context(session, team_id, auth.user_id)
    linked = (
        await session.execute(
            text(
                "select 1 from control.device_team_grants "
                "where device_id = :d and team_id = :t and status = 'active'"
            ),
            {"d": str(device_id), "t": str(team_id)},
        )
    ).first()
    if linked is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="device not found")

    await session.execute(
        text(
            "update control.devices set status = 'revoked', revoked_at = now() "
            "where id = :d and status = 'active'"
        ),
        {"d": str(device_id)},
    )
    await session.execute(
        text(
            "update control.device_team_grants "
            "set status = 'revoked', revoked_by = :u, revoked_at = now() "
            "where device_id = :d and team_id = :t and status = 'active'"
        ),
        {"u": str(auth.user_id), "d": str(device_id), "t": str(team_id)},
    )
    await session.execute(
        text(
            "update control.device_credentials set revoked_at = now() "
            "where device_id = :d and revoked_at is null"
        ),
        {"d": str(device_id)},
    )
    await session.commit()
    return {"device_id": str(device_id), "status": "revoked"}
