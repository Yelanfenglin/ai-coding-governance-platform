"""工件保留期清理任务（D6 Diff 工件生命周期）。

两件事，都只操作 control-api 本地持久卷：
1. 按 `control.artifacts.retention_until` 删除到期工件内容并置 `purged`；
   元数据保留供审计，下载端因 state != active 返回 410。
2. 可选 `--purge-orphans`：删除卷里 DB 已无记录的文件（例如 E2E 清理只清了
   DB、或 INSERT 失败留下的孤儿），带 age 阈值避免误删正在上传的临时文件。

跨团队扫描必须用平台级（迁移）连接绕过 FORCE RLS，与 `app.retention` 一致。
幂等：purged 之后不再命中；文件已不存在也视为清理完成。

CLI：
    python -m app.artifact_retention --once
    python -m app.artifact_retention --once --purge-orphans --orphan-age-seconds 0
    python -m app.artifact_retention --interval 3600 --purge-orphans
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import UTC, datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .artifact_store import KNOWN_KINDS, ArtifactPathError, artifact_path, artifact_root
from .retention import _platform_session_factory, _run
from .settings import settings
from .telemetry import WorkerTelemetry

CANDIDATES = text(
    """
select id, kind, storage_ref from control.artifacts
where state in ('active', 'deleting')
  and retention_until is not null
  and retention_until <= :now
order by retention_until
limit :limit
for update skip locked
"""
)

ALL_IDS = text("select id::text from control.artifacts")

MARK_PURGED = text(
    "update control.artifacts set state = 'purged' "
    "where id = :id and state in ('active', 'deleting')"
)


async def purge_expired_artifacts(
    session: AsyncSession, *, now: datetime | None = None, limit: int = 100
) -> dict[str, int]:
    """处理一批到期工件；返回统计。调用方负责提供平台级连接。"""
    moment = now or datetime.now(UTC)
    rows = (await session.execute(CANDIDATES, {"now": moment, "limit": limit})).all()
    purged = failed = 0
    for artifact_id, kind, storage_ref in rows:
        try:
            path = artifact_path(artifact_id, str(kind))
            expected_ref = f"file://{path.as_posix()}"
        except ArtifactPathError:
            # 路径不合法就绝不删任何文件；只把它置 purged，下载端会 410。
            await session.execute(MARK_PURGED, {"id": str(artifact_id)})
            purged += 1
            continue
        if str(storage_ref) != expected_ref:
            # 非本地卷工件（或 storage_ref 被篡改）：不动文件，仅收口状态。
            await session.execute(MARK_PURGED, {"id": str(artifact_id)})
            purged += 1
            continue
        try:
            path.unlink(missing_ok=True)
        except OSError:
            failed += 1
            continue
        await session.execute(MARK_PURGED, {"id": str(artifact_id)})
        purged += 1
    await session.commit()
    return {"scanned": len(rows), "purged": purged, "failed": failed}


async def purge_orphan_files(
    session: AsyncSession, *, now: datetime | None = None, age_seconds: int = 3600
) -> dict[str, int]:
    """删除卷里 DB 无记录的文件。age_seconds 防止误删正在上传的 .tmp。"""
    root = artifact_root()
    if not root.exists():
        return {"scanned": 0, "removed": 0, "failed": 0}
    rows = (await session.execute(ALL_IDS)).all()
    known = {f"{r[0]}.{kind}" for r in rows for kind in KNOWN_KINDS}
    suffixes = {f".{kind}" for kind in KNOWN_KINDS}
    moment = (now or datetime.now(UTC)).timestamp()
    scanned = removed = failed = 0
    for path in sorted(root.iterdir()):
        if not path.is_file():
            continue
        if path.suffix in suffixes and path.name not in known:
            pass
        elif path.name.endswith(".tmp"):
            pass
        else:
            continue
        scanned += 1
        try:
            # age_seconds=0 表示不设门槛（测试/确定性清理用）；否则时钟抖动导致
            # elapsed 为负时也应视为「新文件」而保留。
            if age_seconds > 0 and moment - path.stat().st_mtime < age_seconds:
                continue
            path.unlink()
            removed += 1
        except OSError:
            failed += 1
    return {"scanned": scanned, "removed": removed, "failed": failed}


async def run_once(
    limit: int = 100,
    *,
    purge_orphans: bool = False,
    orphan_age_seconds: int = 3600,
    now: datetime | None = None,
) -> dict[str, int]:
    engine, factory = _platform_session_factory()
    try:
        async with factory() as session:
            stats = await purge_expired_artifacts(session, now=now, limit=limit)
            if purge_orphans:
                orphans = await purge_orphan_files(
                    session, now=now, age_seconds=orphan_age_seconds
                )
                stats.update({f"orphan_{key}": value for key, value in orphans.items()})
            return stats
    finally:
        await engine.dispose()


async def run_loop(
    interval: int, limit: int, *, purge_orphans: bool, orphan_age_seconds: int
) -> None:
    metrics = WorkerTelemetry("artifact_retention", interval)
    metrics.serve(settings.worker_metrics_port)
    while True:
        try:
            stats = await run_once(
                limit, purge_orphans=purge_orphans, orphan_age_seconds=orphan_age_seconds
            )
        except Exception:
            metrics.error()
            raise
        metrics.record(stats)
        print(f"artifact retention: {stats}", flush=True)
        await asyncio.sleep(interval)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Purge expired / orphaned artifacts")
    parser.add_argument("--once", action="store_true", help="run a single batch and exit")
    parser.add_argument("--interval", type=int, default=3600, help="seconds between batches")
    parser.add_argument("--limit", type=int, default=100, help="max artifacts per batch")
    parser.add_argument("--purge-orphans", action="store_true",
                        help="also delete files with no DB record")
    parser.add_argument("--orphan-age-seconds", type=int, default=3600,
                        help="minimum age of orphan files before deletion")
    args = parser.parse_args(argv)

    if args.once:
        stats = _run(run_once(args.limit, purge_orphans=args.purge_orphans,
                              orphan_age_seconds=args.orphan_age_seconds))
        print(f"artifact retention: {stats}")
        return 0
    _run(run_loop(args.interval, args.limit, purge_orphans=args.purge_orphans,
                  orphan_age_seconds=args.orphan_age_seconds))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
