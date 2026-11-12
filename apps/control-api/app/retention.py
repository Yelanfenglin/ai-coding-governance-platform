"""Prompt 保留期清理任务（方案 §3.1 / §5）。

平台级后台任务：跨团队扫描，必须用迁移连接（超级用户）跑——它要越过 FORCE RLS
处理所有团队的工单，不能用最小权限的 control_api_app。副作用只有两件：
1. prompt 转 purged（同时清空密文/nonce/version/artifact_ref，满足 DDL 的 CHECK）；
2. 仍未派工的工单转 CANCELLED，并追加一条 `ticket.prompt_purged` 事件。

幂等：处理过的工单 `prompt_storage='purged'`，不会再被候选查询命中。
CLI：`python -m app.retention --once`（cron 友好）；`--interval` 常驻轮询。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from .events import append_ticket_event, ensure_stream_cursor
from .settings import settings

#: 这些状态还没真正派出去；Prompt 被清除后必须取消，避免 410 的僵尸工单。
UNASSIGNED = ("QUEUED", "BLOCKED", "DISPATCHING", "CANCELLING")
TERMINAL = ("COMPLETED", "CANCELLED", "FAILED")


CANDIDATES = text(
    """
select t.id, t.team_id, t.status
from control.tickets t
where t.prompt_storage in ('inline', 'artifact')
  and (
    t.prompt_expires_at <= :now
    or (
      t.status in ('COMPLETED', 'CANCELLED', 'FAILED')
      and coalesce(
        (select max(e.emitted_at) from control.ticket_events e
          where e.ticket_id = t.id
            and e.type = 'ticket.status_changed'
            and e.payload->>'to' in ('COMPLETED', 'CANCELLED', 'FAILED')),
        t.updated_at
      ) <= :now - make_interval(days => :delivery_days)
    )
  )
order by t.prompt_expires_at
limit :limit
for update skip locked
"""
)

PURGE = text(
    """
update control.tickets
set prompt_storage = 'purged',
    prompt_ciphertext = null,
    prompt_nonce = null,
    prompt_key_version = null,
    prompt_artifact_ref = null,
    prompt_purged_at = :now,
    status = case when status in ('QUEUED', 'BLOCKED', 'DISPATCHING', 'CANCELLING')
                  then 'CANCELLED' else status end,
    updated_at = :now
where id = :id and prompt_storage in ('inline', 'artifact')
returning status
"""
)


async def purge_expired_prompts(
    session: AsyncSession, *, now: datetime | None = None, limit: int = 100
) -> dict[str, int]:
    """处理一批到期 Prompt；返回统计。调用方负责提供平台级连接。"""
    moment = now or datetime.now(UTC)
    candidates = (
        await session.execute(
            CANDIDATES,
            {
                "now": moment,
                "delivery_days": settings.prompt_delivery_retention_days,
                "limit": limit,
            },
        )
    ).all()

    purged = cancelled = 0
    for ticket_id, team_id, previous_status in candidates:
        row = (
            await session.execute(PURGE, {"now": moment, "id": str(ticket_id)})
        ).first()
        if row is None:  # 并发下已被别的 worker 处理
            continue
        purged += 1
        if str(row[0]) == "CANCELLED" and str(previous_status) != "CANCELLED":
            cancelled += 1
            await ensure_stream_cursor(session, ticket_id)
            await append_ticket_event(
                session,
                team_id=team_id,
                ticket_id=ticket_id,
                event_type="ticket.prompt_purged",
                payload={
                    "reason": "retention_expired",
                    "previous_status": str(previous_status),
                },
            )
    await session.commit()
    return {"scanned": len(candidates), "purged": purged, "cancelled": cancelled}


def _platform_session_factory() -> tuple[Any, async_sessionmaker[AsyncSession]]:
    # 迁移连接（rag 超级用户）：跨团队清理必须绕过 RLS。
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    return engine, factory


async def run_once(limit: int = 100) -> dict[str, int]:
    engine, factory = _platform_session_factory()
    try:
        async with factory() as session:
            return await purge_expired_prompts(session, limit=limit)
    finally:
        await engine.dispose()


async def run_loop(interval: int, limit: int) -> None:
    while True:
        stats = await run_once(limit)
        print(f"prompt retention: {stats}", flush=True)
        await asyncio.sleep(interval)


def _run(coro: Any) -> Any:
    """Windows 上必须用 SelectorEventLoop；psycopg async 不支持 Proactor。"""
    if sys.platform == "win32":
        loop = asyncio.SelectorEventLoop()
        try:
            return loop.run_until_complete(coro)
        finally:
            loop.close()
    return asyncio.run(coro)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Purge expired prompts")
    parser.add_argument("--once", action="store_true", help="run a single batch and exit")
    parser.add_argument("--interval", type=int, default=3600, help="seconds between batches")
    parser.add_argument("--limit", type=int, default=100, help="max tickets per batch")
    args = parser.parse_args(argv)

    if args.once:
        stats = _run(run_once(args.limit))
        print(f"prompt retention: {stats}")
        return 0
    _run(run_loop(args.interval, args.limit))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
