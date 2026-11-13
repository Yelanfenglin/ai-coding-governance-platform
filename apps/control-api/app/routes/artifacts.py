from __future__ import annotations

import json
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..artifact_store import ArtifactPathError, artifact_path
from ..db import get_session, set_tenant_context
from ..deps import AuthContext, require_team_role
from ..settings import settings

router = APIRouter(prefix="/api/v1/teams/{team_id}/artifacts", tags=["artifacts"])


def _stamp(value: object) -> str:
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


class ArtifactStage(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    storage_ref: str = Field(min_length=1, max_length=500)
    sha256: str = Field(min_length=64, max_length=64)
    size_bytes: int = Field(ge=0)
    content_class: Literal["internal", "sensitive", "secret"] = "sensitive"


@router.post("", status_code=status.HTTP_201_CREATED)
async def stage_artifact(
    team_id: UUID,
    body: ArtifactStage,
    auth: AuthContext = Depends(require_team_role("member")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    """预分配 artifact_id 并落 staging；staging 工件不允许用于派工。"""
    await set_tenant_context(session, team_id, auth.user_id)
    artifact_id = uuid4()
    row = (
        await session.execute(
            text(
                "insert into control.artifacts "
                "(id, team_id, kind, content_class, storage_ref, sha256, size_bytes, "
                " state, retention_until) "
                "values (:id, :t, 'prompt', :cc, :ref, :sha, :size, 'staging', "
                "        now() + make_interval(days => :abs_days)) "
                "returning id, state"
            ),
            {
                "id": str(artifact_id), "t": str(team_id), "cc": body.content_class,
                "ref": body.storage_ref, "sha": body.sha256, "size": body.size_bytes,
                "abs_days": settings.prompt_absolute_retention_days,
            },
        )
    ).first()
    await session.commit()
    return {"id": str(row[0]), "state": row[1]}


@router.get("")
async def list_artifacts(
    team_id: UUID,
    ticket_id: UUID | None = None,
    auth: AuthContext = Depends(require_team_role("member")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    """工件列表。`available=false` 表示元数据在但内容不在（设备未上传/已清理）。"""
    await set_tenant_context(session, team_id, auth.user_id)
    sql = (
        "select id, ticket_id, kind, sha256, size_bytes, state, created_at "
        "from control.artifacts where team_id = :t"
    )
    params: dict[str, object] = {"t": str(team_id)}
    if ticket_id is not None:
        sql += " and ticket_id = :ticket"
        params["ticket"] = str(ticket_id)
    sql += " order by created_at desc"
    rows = (await session.execute(text(sql), params)).all()

    def _available(row: object) -> bool:
        if str(row[5]) != "active":  # type: ignore[index]
            return False
        try:
            return artifact_path(row[0], str(row[2])).exists()  # type: ignore[index]
        except ArtifactPathError:
            return False

    return {
        "artifacts": [
            {
                "id": str(r[0]),
                "ticket_id": str(r[1]) if r[1] else None,
                "kind": r[2],
                "sha256": r[3],
                "size_bytes": int(r[4]),
                "state": r[5],
                "created_at": _stamp(r[6]),
                "available": _available(r),
            }
            for r in rows
        ]
    }


@router.get("/{artifact_id}")
async def download_artifact(
    team_id: UUID,
    artifact_id: UUID,
    auth: AuthContext = Depends(require_team_role("member")),
    session: AsyncSession = Depends(get_session),
) -> Response:
    """下载工件内容（A0a 走本地持久卷），并写 `artifact.downloaded` 审计。"""
    await set_tenant_context(session, team_id, auth.user_id)
    row = (
        await session.execute(
            text(
                "select ticket_id, kind, sha256, size_bytes, state from control.artifacts "
                "where id = :id and team_id = :t"
            ),
            {"id": str(artifact_id), "t": str(team_id)},
        )
    ).first()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="artifact not found")
    ticket_id, kind, sha256, size_bytes, state = row[0], str(row[1]), row[2], int(row[3]), str(row[4])
    if state != "active":
        raise HTTPException(status_code=status.HTTP_410_GONE,
                            detail=f"artifact is {state}")
    try:
        path = artifact_path(artifact_id, kind)
    except ArtifactPathError as exc:
        raise HTTPException(status_code=status.HTTP_410_GONE,
                            detail="artifact path is not valid") from exc
    if not path.exists():
        raise HTTPException(status_code=status.HTTP_410_GONE,
                            detail="artifact content unavailable")

    await session.execute(
        text(
            "insert into control.audit_events "
            "(scope, team_id, actor_user_id, action, resource_type, resource_id, result, metadata) "
            "values ('tenant', :t, :u, 'artifact.downloaded', 'artifact', :id, 'allow', "
            "        cast(:m as jsonb))"
        ),
        {
            "t": str(team_id), "u": str(auth.user_id), "id": str(artifact_id),
            "m": json.dumps({"kind": kind, "size_bytes": size_bytes,
                             "sha256": sha256, "ticket_id": str(ticket_id) if ticket_id else None}),
        },
    )
    await session.commit()
    return Response(content=path.read_bytes(), media_type="text/plain; charset=utf-8")


@router.post("/{artifact_id}/activate")
async def activate_artifact(
    team_id: UUID,
    artifact_id: UUID,
    auth: AuthContext = Depends(require_team_role("member")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    """staging -> active 的 CAS；重复激活或不存在都返回 409。"""
    await set_tenant_context(session, team_id, auth.user_id)
    row = (
        await session.execute(
            text(
                "update control.artifacts set state = 'active' "
                "where id = :id and team_id = :t and state = 'staging' returning id"
            ),
            {"id": str(artifact_id), "t": str(team_id)},
        )
    ).first()
    if row is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail="artifact is not in staging state")
    await session.commit()
    return {"id": str(row[0]), "state": "active"}
