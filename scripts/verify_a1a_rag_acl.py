"""A1a RAG ACL 真实验收：documents 按 team_id 解析，跨团队 0 命中。

连接真实 rag_kb；写入两个团队的文档后直接调用仓库的 resolve_search_documents，
它正是检索入口生成 Milvus document_ids 的前置步骤。不调用 embedding/Milvus。
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import os

from app.db.models import Document, DocumentStatus
from app.db.repo import RagRepository
from app.db.repo import SearchScope as RepoSearchScope
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

DEFAULT_URL = "postgresql+psycopg://rag:ragcompose2026@127.0.0.1:5433/rag_kb"
PRODUCT = "aclverify"


def _doc(team_id: str, sha_seed: str) -> Document:
    return Document(
        team_id=team_id,
        product=PRODUCT,
        version="V1.0",
        language="zh-CN",
        title=f"ACL verify {team_id}",
        filename=f"{team_id}.pdf",
        file_sha256=hashlib.sha256(sha_seed.encode()).hexdigest(),
        status=DocumentStatus.PARSED,
        current=True,
        progress=100,
    )


async def _run(url: str) -> int:
    engine = create_async_engine(url, pool_pre_ping=True)
    checks: list[tuple[str, bool]] = []
    try:
        async with AsyncSession(engine) as session:
            await session.execute(
                delete(Document).where(Document.product == PRODUCT)
            )
            session.add_all([_doc("team-a", "a"), _doc("team-b", "b")])
            await session.commit()

        async with AsyncSession(engine) as session:
            repo = RagRepository(session)
            docs_a = await repo.resolve_search_documents(
                RepoSearchScope(product=PRODUCT, version="V1.0", team_id="team-a")
            )
            docs_b = await repo.resolve_search_documents(
                RepoSearchScope(product=PRODUCT, version="V1.0", team_id="team-b")
            )
            docs_legacy = await repo.resolve_search_documents(
                RepoSearchScope(product=PRODUCT, version="V1.0", team_id="legacy")
            )
            docs_unversioned = await repo.resolve_search_documents(
                RepoSearchScope(product=PRODUCT, version=None, team_id="team-a")
            )

        checks.append(
            ("team-a sees only team-a", [d.team_id for d in docs_a] == ["team-a"])
        )
        checks.append(
            ("team-b sees only team-b", [d.team_id for d in docs_b] == ["team-b"])
        )
        checks.append(("legacy sees nothing", len(docs_legacy) == 0))
        checks.append(
            ("unversioned query still team-scoped",
             [d.team_id for d in docs_unversioned] == ["team-a"])
        )
    finally:
        async with AsyncSession(engine) as session:
            await session.execute(delete(Document).where(Document.product == PRODUCT))
            await session.commit()
        await engine.dispose()

    failed = 0
    for label, ok in checks:
        print(f"{'PASS' if ok else 'FAIL'}  {label}")
        failed += 0 if ok else 1
    if failed:
        print("\n=== A1a RAG ACL FAILED ===")
        return 1
    print("\n=== A1a RAG ACL PASSED ===")
    return 0


def main() -> int:
    if os.name == "nt":
        # psycopg async 不支持 ProactorEventLoop（Windows 默认）。
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--database-url",
        default=os.environ.get("RAG_DATABASE_URL", DEFAULT_URL),
    )
    return asyncio.run(_run(parser.parse_args().database_url))


if __name__ == "__main__":
    raise SystemExit(main())
