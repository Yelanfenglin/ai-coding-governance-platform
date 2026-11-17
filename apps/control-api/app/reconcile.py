"""租约过期对账（D5-4 第二批 / §3.6）。

执行租约（execution lease）过期意味着 daemon 失联或崩溃：把 assignment 置
INTERRUPTED、ticket 置 INTERRUPTED，删除过期租约并追加事件。是否自动重排由
retry_assignment 决定（effect_status='unknown' 时必须人工对账，不自动重派）。

平台级任务，用迁移连接（rag）跨团队扫描；CLI：
    python -m app.reconcile --once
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
from .telemetry import WorkerTelemetry

EXPIRED = text(
    """
select l.assignment_id, a.team_id, a.ticket_id
from control.assignment_leases l
join control.assignments a on a.id = l.assignment_id
where l.lease_kind = 'execution'
  and l.expires_at < :now
  and a.state in ('CLAIMED', 'RUNNING')
order by l.expires_at
limit :limit
for update of l skip locked
"""
)

INTERRUPT = text(
    """
update control.assignments set state = 'INTERRUPTED'
where id = :a and state in ('CLAIMED', 'RUNNING')
returning id
"""
)


async def reconcile_expired_leases(
    session: AsyncSession, *, now: datetime | None = None, limit: int = 100
) -> dict[str, int]:
    moment = now or datetime.now(UTC)
    rows = (
        await session.execute(EXPIRED, {"now": moment, "limit": limit})
    ).all()

    interrupted = 0
    for assignment_id, team_id, ticket_id in rows:
        changed = (
            await session.execute(INTERRUPT, {"a": str(assignment_id)})
        ).first()
        if changed is None:  # 并发下已被 claim/ack 推进
            continue
        await session.execute(
            text(
                "update control.tickets set status = 'INTERRUPTED', updated_at = :now "
                "where id = :id and team_id = :t"
            ),
            {"now": moment, "id": str(ticket_id), "t": str(team_id)},
        )
        await session.execute(
            text(
                "delete from control.assignment_leases "
                "where assignment_id = :a and lease_kind = 'execution'"
            ),
            {"a": str(assignment_id)},
        )
        await ensure_stream_cursor(session, ticket_id)
        await append_ticket_event(
            session,
            team_id=team_id,
            ticket_id=ticket_id,
            event_type="ticket.assignment_interrupted",
            payload={"assignment_id": str(assignment_id),
                     "reason": "execution lease expired"},
            assignment_id=assignment_id,
        )
        interrupted += 1
    await session.commit()
    return {"scanned": len(rows), "interrupted": interrupted}


EXPIRED_OFFERS = text(
    """
select c.assignment_id, c.team_id, a.ticket_id
from control.dispatch_commands c
join control.assignments a on a.id = c.assignment_id
where c.kind = 'offer' and c.state in ('pending', 'sent')
  and c.expires_at < :now and a.state = 'OFFERED'
order by c.expires_at
limit :limit
for update of c skip locked
"""
)


async def reconcile_expired_offers(
    session: AsyncSession, *, now: datetime | None = None, limit: int = 100
) -> dict[str, int]:
    """回收「从未领取、offer 命令已过期」的 OFFERED assignment，释放工作区。

    daemon 掉线错过 offer 后 assignment 停在 OFFERED，活跃部分唯一索引会让同一
    workspace 无法再派工；执行租约扫描看不到它（没有 execution lease），必须单独回收。
    """
    moment = now or datetime.now(UTC)
    rows = (await session.execute(EXPIRED_OFFERS, {"now": moment, "limit": limit})).all()
    expired = 0
    for assignment_id, team_id, ticket_id in rows:
        changed = (
            await session.execute(
                text(
                    "update control.assignments set state = 'CANCELLED', finished_at = now() "
                    "where id = :a and state = 'OFFERED' returning id"
                ),
                {"a": str(assignment_id)},
            )
        ).first()
        if changed is None:
            continue
        await session.execute(
            text(
                "update control.tickets set status = 'CANCELLED', updated_at = :now "
                "where id = :id and team_id = :t "
                "  and status in ('QUEUED', 'DISPATCHING', 'BLOCKED')"
            ),
            {"now": moment, "id": str(ticket_id), "t": str(team_id)},
        )
        await session.execute(
            text(
                "update control.dispatch_commands set state = 'expired' "
                "where assignment_id = :a and kind = 'offer' and state in ('pending', 'sent')"
            ),
            {"a": str(assignment_id)},
        )
        await ensure_stream_cursor(session, ticket_id)
        await append_ticket_event(
            session,
            team_id=team_id,
            ticket_id=ticket_id,
            event_type="ticket.offer_expired",
            payload={"assignment_id": str(assignment_id),
                     "reason": "offer expired before claim"},
            assignment_id=assignment_id,
        )
        expired += 1
    await session.commit()
    return {"scanned": len(rows), "expired": expired}


def _platform_session_factory() -> tuple[Any, async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    return engine, factory


async def run_once(limit: int = 100) -> dict[str, int]:
    engine, factory = _platform_session_factory()
    try:
        async with factory() as session:
            leases = await reconcile_expired_leases(session, limit=limit)
            offers = await reconcile_expired_offers(session, limit=limit)
            return {
                **leases,
                "offers_scanned": offers["scanned"],
                "offers_expired": offers["expired"],
            }
    finally:
        await engine.dispose()


async def run_loop(interval: int, limit: int) -> None:
    metrics = WorkerTelemetry("reconcile", interval)
    metrics.serve(settings.worker_metrics_port)
    while True:
        try:
            stats = await run_once(limit)
        except Exception:
            metrics.error()
            raise
        metrics.record(stats)
        print(f"lease reconcile: {stats}", flush=True)
        await asyncio.sleep(interval)


def _run(coro: Any) -> Any:
    if sys.platform == "win32":
        loop = asyncio.SelectorEventLoop()
        try:
            return loop.run_until_complete(coro)
        finally:
            loop.close()
    return asyncio.run(coro)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Reconcile expired execution leases")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--interval", type=int, default=300)
    parser.add_argument("--limit", type=int, default=100)
    args = parser.parse_args(argv)

    if args.once:
        stats = _run(run_once(args.limit))
        print(f"lease reconcile: {stats}")
        return 0
    _run(run_loop(args.interval, args.limit))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
