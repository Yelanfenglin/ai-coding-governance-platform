from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from fastapi import Cookie, Depends, Header, HTTPException, Request, status
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .db import get_session
from .security import CSRF_COOKIE, CSRF_HEADER, token_hash


@dataclass(frozen=True)
class AuthContext:
    session_id: UUID
    user_id: UUID
    email: str
    display_name: str
    csrf_hash: str


async def current_auth(
    control_session: str | None = Cookie(default=None),
    session: AsyncSession = Depends(get_session),
) -> AuthContext:
    if not control_session:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="authentication required")
    row = (
        await session.execute(
            text(
                "select s.id, u.id, u.email, u.display_name, s.csrf_hash "
                "from control.auth_sessions s "
                "join control.users u on u.id = s.user_id "
                "where s.token_hash = :h and s.revoked_at is null "
                "  and s.idle_expires_at > now() and s.absolute_expires_at > now() "
                "  and u.is_active"
            ),
            {"h": token_hash(control_session)},
        )
    ).first()
    if row is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="session expired or revoked")
    return AuthContext(
        session_id=row[0], user_id=row[1], email=row[2], display_name=row[3], csrf_hash=row[4]
    )


def _verify_csrf(
    auth: AuthContext,
    x_csrf_token: str | None,
    control_csrf: str | None,
) -> AuthContext:
    if not x_csrf_token or not control_csrf or x_csrf_token != control_csrf:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="csrf token missing or mismatched")
    if token_hash(x_csrf_token) != auth.csrf_hash:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="csrf token invalid")
    return auth


async def require_csrf(
    auth: AuthContext = Depends(current_auth),
    x_csrf_token: str | None = Header(default=None, alias=CSRF_HEADER),
    control_csrf: str | None = Cookie(default=None, alias=CSRF_COOKIE),
) -> AuthContext:
    return _verify_csrf(auth, x_csrf_token, control_csrf)


async def current_teams(
    auth: AuthContext = Depends(current_auth), session: AsyncSession = Depends(get_session)
) -> list[dict[str, object]]:
    rows = (
        await session.execute(
            text(
                "select t.id, t.slug, t.name, m.role from control.team_memberships m "
                "join control.teams t on t.id = m.team_id "
                "where m.user_id = :u and m.status = 'active' and t.deleted_at is null "
                "order by t.slug"
            ),
            {"u": str(auth.user_id)},
        )
    ).all()
    return [{"id": str(r[0]), "slug": r[1], "name": r[2], "role": r[3]} for r in rows]


def require_team_role(required: str):
    """RBAC 依赖工厂：要求当前用户在指定团队内具备某角色。

    用法：`Depends(require_team_role("admin"))`，需同时传 team_id 路径参数。
    """

    async def _check(
        request: Request,
        team_id: UUID,
        auth: AuthContext = Depends(current_auth),
        x_csrf_token: str | None = Header(default=None, alias=CSRF_HEADER),
        control_csrf: str | None = Cookie(default=None, alias=CSRF_COOKIE),
        session: AsyncSession = Depends(get_session),
    ) -> AuthContext:
        # Session-backed state changes must present the CSRF token. GET/HEAD/OPTIONS
        # stay readable without it; webhooks and device WSS use separate auth paths.
        if request.method.upper() not in {"GET", "HEAD", "OPTIONS"}:
            _verify_csrf(auth, x_csrf_token, control_csrf)
        row = (
            await session.execute(
                text(
                    "select m.role from control.team_memberships m "
                    "where m.team_id = :t and m.user_id = :u and m.status = 'active'"
                ),
                {"t": str(team_id), "u": str(auth.user_id)},
            )
        ).first()
        if row is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="team not found")
        rank = {"viewer": 1, "member": 2, "admin": 3}
        if rank.get(row[0], 0) < rank.get(required, 99):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="insufficient role")
        return auth

    return _check
