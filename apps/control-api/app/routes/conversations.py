from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session, set_tenant_context
from ..deps import AuthContext, require_team_role

router = APIRouter(
    prefix="/api/v1/teams/{team_id}/projects/{project_id}/conversations",
    tags=["conversations"],
)


class ConversationCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(default="New conversation", min_length=1, max_length=200)


def _stamp(value: object) -> str:
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_conversation(
    team_id: UUID,
    project_id: UUID,
    body: ConversationCreate,
    auth: AuthContext = Depends(require_team_role("member")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    """conversations 无 RLS：先校验 project 归属，再显式绑定 team_id 插入。"""
    await set_tenant_context(session, team_id, auth.user_id)
    project = (
        await session.execute(
            text("select id from control.projects where id = :p and team_id = :t"),
            {"p": str(project_id), "t": str(team_id)},
        )
    ).first()
    if project is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="project not found")
    row = (
        await session.execute(
            text(
                "insert into control.conversations (team_id, project_id, owner_id, title) "
                "values (:t, :p, :u, :title) returning id, created_at"
            ),
            {"t": str(team_id), "p": str(project_id), "u": str(auth.user_id),
             "title": body.title},
        )
    ).first()
    await session.commit()
    return {
        "id": str(row[0]),
        "team_id": str(team_id),
        "project_id": str(project_id),
        "title": body.title,
        "created_at": _stamp(row[1]),
    }


@router.get("")
async def list_conversations(
    team_id: UUID,
    project_id: UUID,
    auth: AuthContext = Depends(require_team_role("member")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    await set_tenant_context(session, team_id, auth.user_id)
    rows = (
        await session.execute(
            text(
                "select id, title, created_at from control.conversations "
                "where team_id = :t and project_id = :p order by created_at desc"
            ),
            {"t": str(team_id), "p": str(project_id)},
        )
    ).all()
    return {
        "conversations": [
            {"id": str(r[0]), "title": r[1], "created_at": _stamp(r[2])} for r in rows
        ]
    }
