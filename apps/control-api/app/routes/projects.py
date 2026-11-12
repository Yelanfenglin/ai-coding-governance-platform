from __future__ import annotations

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session, set_tenant_context
from ..deps import AuthContext, require_team_role

router = APIRouter(prefix="/api/v1/teams/{team_id}/projects", tags=["projects"])

_SELECT = (
    "select id, slug, name, repo_provider, default_branch, created_at "
    "from control.projects"
)


def _out(row: object) -> dict[str, object]:
    return {
        "id": str(row[0]),
        "slug": row[1],
        "name": row[2],
        "repo_provider": row[3],
        "default_branch": row[4],
        "created_at": row[5].isoformat() if hasattr(row[5], "isoformat") else str(row[5]),
    }


class ProjectCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    slug: str = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9][a-z0-9-]*$")
    name: str = Field(min_length=1, max_length=200)
    repo_provider: Literal["gitea", "github", "none"] = "none"
    default_branch: str | None = None


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_project(
    team_id: UUID,
    body: ProjectCreate,
    response: Response,
    auth: AuthContext = Depends(require_team_role("admin")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    """按 (team_id, slug) 自然键幂等；重复提交返回既有项目且不新建第二行。

    projects 没有 RLS，所有查询都显式带 team_id，不能依赖租户上下文兜底。
    """

    await set_tenant_context(session, team_id, auth.user_id)
    params = {"t": str(team_id), "s": body.slug}
    existing = (
        await session.execute(text(_SELECT + " where team_id = :t and slug = :s"), params)
    ).first()
    if existing is not None:
        response.status_code = status.HTTP_200_OK
        return _out(existing)

    await session.execute(
        text(
            "insert into control.projects "
            "(team_id, owner_id, slug, name, repo_provider, default_branch) "
            "values (:t, :u, :s, :n, :rp, :db) "
            "on conflict (team_id, slug) do nothing"
        ),
        {
            "t": str(team_id),
            "u": str(auth.user_id),
            "s": body.slug,
            "n": body.name,
            "rp": body.repo_provider,
            "db": body.default_branch,
        },
    )
    await session.commit()
    # commit 会结束事务并复位 SET LOCAL；projects 无 RLS，这里只需显式 team_id。
    created = (
        await session.execute(text(_SELECT + " where team_id = :t and slug = :s"), params)
    ).first()
    if created is None:  # pragma: no cover - 并发竞态下的兜底
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="project conflict")
    return _out(created)


@router.get("")
async def list_projects(
    team_id: UUID,
    auth: AuthContext = Depends(require_team_role("member")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    await set_tenant_context(session, team_id, auth.user_id)
    rows = (
        await session.execute(
            text(
                _SELECT
                + " where team_id = :t and archived_at is null order by created_at desc"
            ),
            {"t": str(team_id)},
        )
    ).all()
    return {"projects": [_out(row) for row in rows]}
