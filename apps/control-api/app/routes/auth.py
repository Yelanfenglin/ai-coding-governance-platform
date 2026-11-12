from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .. import security
from ..db import get_session
from ..deps import AuthContext, current_auth, require_csrf
from ..settings import settings

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=1024)


class UserOut(BaseModel):
    id: str
    email: str
    display_name: str


@router.post("/login")
async def login(body: LoginRequest, response: Response, session: AsyncSession = Depends(get_session)):
    row = (
        await session.execute(
            text(
                "select id, password_hash, display_name from control.users "
                "where lower(email) = lower(:e) and is_active"
            ),
            {"e": body.email},
        )
    ).first()
    if row is None or not security.verify_password(body.password, row[1]):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="invalid credentials")

    token = security.new_token()
    csrf = security.new_csrf_token()
    ttl = timedelta(hours=settings.session_ttl_hours)
    await session.execute(
        text(
            "insert into control.auth_sessions "
            "(user_id, token_hash, csrf_hash, idle_expires_at, absolute_expires_at) "
            "values (:u, :th, :ch, :idle, :abs)"
        ),
        {
            "u": str(row[0]),
            "th": security.token_hash(token),
            "ch": security.token_hash(csrf),
            "idle": datetime.now(UTC) + ttl,
            "abs": datetime.now(UTC) + ttl,
        },
    )
    await session.commit()

    common = {"httponly": True, "secure": settings.cookie_secure, "samesite": "lax", "path": "/"}
    response.set_cookie(security.SESSION_COOKIE, token, max_age=int(ttl.total_seconds()), **common)
    response.set_cookie(
        security.CSRF_COOKIE,
        csrf,
        max_age=int(ttl.total_seconds()),
        httponly=False,
        secure=settings.cookie_secure,
        samesite="lax",
        path="/",
    )
    return {
        "user": {"id": str(row[0]), "email": body.email, "display_name": row[2]},
        "csrf_token": csrf,
    }


@router.post("/logout")
async def logout(
    response: Response,
    auth: AuthContext = Depends(require_csrf),
    session: AsyncSession = Depends(get_session),
):
    await session.execute(
        text("update control.auth_sessions set revoked_at = now() where id = :s"), {"s": str(auth.session_id)}
    )
    await session.commit()
    response.delete_cookie(security.SESSION_COOKIE, path="/")
    response.delete_cookie(security.CSRF_COOKIE, path="/")
    return {"ok": True}


@router.get("/me")
async def me(auth: AuthContext = Depends(current_auth), session: AsyncSession = Depends(get_session)):
    rows = (
        await session.execute(
            text(
                "select t.id, t.slug, t.name, m.role from control.team_memberships m "
                "join control.teams t on t.id = m.team_id "
                "where m.user_id = :u and m.status = 'active' and t.deleted_at is null order by t.slug"
            ),
            {"u": str(auth.user_id)},
        )
    ).all()
    return {
        "user": {"id": str(auth.user_id), "email": auth.email, "display_name": auth.display_name},
        "teams": [{"id": str(r[0]), "slug": r[1], "name": r[2], "role": r[3]} for r in rows],
    }
