from __future__ import annotations

from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session, set_tenant_context
from ..deps import AuthContext, require_team_role
from ..settings import settings

router = APIRouter(prefix="/api/v1/teams/{team_id}/artifacts", tags=["artifacts"])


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
