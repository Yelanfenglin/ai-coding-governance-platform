from __future__ import annotations

from collections.abc import AsyncIterator
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from .settings import settings

engine = create_async_engine(settings.database_url, pool_pre_ping=True, pool_size=5, max_overflow=10)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


async def get_session() -> AsyncIterator[AsyncSession]:
    async with SessionLocal() as session:
        yield session


async def set_tenant_context(session: AsyncSession, team_id: UUID, user_id: UUID) -> None:
    """每个请求事务必须调用；用 set_config(..., true) 保证连接池复用不串租户。"""
    await session.execute(text("select set_config('app.team_id', :v, true)"), {"v": str(team_id)})
    await session.execute(text("select set_config('app.user_id', :v, true)"), {"v": str(user_id)})


async def clear_tenant_context(session: AsyncSession) -> None:
    await session.execute(text("select set_config('app.team_id', '', true)"))
    await session.execute(text("select set_config('app.user_id', '', true)"))
