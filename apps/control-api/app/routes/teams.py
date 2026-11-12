from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session, set_tenant_context
from ..deps import AuthContext, require_team_role

router = APIRouter(prefix="/api/v1/teams", tags=["teams"])


@router.get("/{team_id}/overview")
async def team_overview(
    team_id: UUID,
    auth: AuthContext = Depends(require_team_role("member")),
    session: AsyncSession = Depends(get_session),
) -> dict[str, object]:
    """团队作用域端点：RBAC 通过后显式绑定租户上下文，RLS 才开始放行数据。

    返回 tenant_context / visible_tickets，便于负测确认 set_config 与 RLS 真的接上了，
    而不是只看 HTTP 状态码。
    """

    await set_tenant_context(session, team_id, auth.user_id)
    team = (
        await session.execute(
            text("select slug, name from control.teams where id = :t"), {"t": str(team_id)}
        )
    ).first()
    context = (
        await session.execute(text("select current_setting('app.team_id', true)"))
    ).scalar()
    visible = (
        await session.execute(text("select count(*) from control.tickets"))
    ).scalar()
    return {
        "team_id": str(team_id),
        "slug": team[0] if team else None,
        "name": team[1] if team else None,
        "tenant_context": context,
        "visible_tickets": int(visible or 0),
    }
