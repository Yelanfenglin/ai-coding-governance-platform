from __future__ import annotations

from collections.abc import AsyncIterator
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from .settings import settings

#: 应用连接一律用最小权限角色，绝不使用 rag（超级用户 + BYPASSRLS）。
engine = create_async_engine(
    settings.app_database_url, pool_pre_ping=True, pool_size=5, max_overflow=10
)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

#: 每个请求事务都降到这个角色；control_api 非超级用户、非 BYPASSRLS，RLS 才会生效。
APP_ROLE = "control_api"


async def set_app_role(session: AsyncSession) -> None:
    """事务内降权。SET LOCAL 随事务结束自动复位，连接池复用不会串角色。"""
    await session.execute(text(f"set local role {APP_ROLE}"))


async def app_role_state(session: AsyncSession) -> dict[str, object]:
    """给 /health/ready 用：检查登录角色（session_user，不是降权后的 current_user）。"""
    row = (
        await session.execute(
            text(
                "select session_user::text, "
                "       (select rolsuper or rolbypassrls from pg_roles "
                "         where rolname = session_user) as privileged, "
                "       pg_has_role(session_user, :role, 'MEMBER') as member"
            ),
            {"role": APP_ROLE},
        )
    ).first()
    if row is None:
        return {"session_user": None, "privileged": True, "member": False}
    return {
        "session_user": str(row[0]),
        "privileged": bool(row[1]),
        "member": bool(row[2]),
    }


async def get_session() -> AsyncIterator[AsyncSession]:
    async with SessionLocal() as session:
        await set_app_role(session)
        yield session


async def set_tenant_context(session: AsyncSession, team_id: UUID, user_id: UUID) -> None:
    """每个请求事务必须调用；用 set_config(..., true) 保证连接池复用不串租户。"""
    await session.execute(text("select set_config('app.team_id', :v, true)"), {"v": str(team_id)})
    await session.execute(text("select set_config('app.user_id', :v, true)"), {"v": str(user_id)})


async def clear_tenant_context(session: AsyncSession) -> None:
    await session.execute(text("select set_config('app.team_id', '', true)"))
    await session.execute(text("select set_config('app.user_id', '', true)"))
