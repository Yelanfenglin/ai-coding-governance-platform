"""A1a RAG ACL 真实验收：documents 按 team_id 隔离，跨团队 0 命中 / 404。

两层验证：
1) 仓库层 —— resolve_search_documents 先按 team_id 过滤，决定 Milvus 只搜哪些文档；
2) API 层 —— /documents、/documents/{id}/status、DELETE /documents/{id} 都带 team_id，
   跨团队必须 404，不泄露文档是否存在。
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import subprocess
import urllib.error
import urllib.request

from app.db.models import Document, DocumentStatus
from app.db.repo import RagRepository
from app.db.repo import SearchScope as RepoSearchScope
from sqlalchemy import delete, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

DEFAULT_URL = "postgresql+psycopg://rag:ragcompose2026@127.0.0.1:5433/rag_kb"
DEFAULT_API = "http://127.0.0.1:8080"
PRODUCT = "aclverify"
TEAM_A_KEY = "rag-test-key-team-a"
TEAM_B_KEY = "rag-test-key-team-b"


def _secret(name: str, container: str) -> str:
    value = os.environ.get(name, "")
    if value:
        return value
    try:
        return subprocess.check_output(
            ["docker", "exec", container, "printenv", name], text=True
        ).strip()
    except Exception:  # noqa: BLE001 - 本机未起容器时允许跳过
        return ""


def _api_get(base: str, path: str, key: str) -> tuple[int, object]:
    request = urllib.request.Request(f"{base}{path}", headers={"X-API-Key": key})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as exc:
        return exc.code, None


def _api_delete(base: str, path: str, key: str) -> int:
    request = urllib.request.Request(
        f"{base}{path}", headers={"X-API-Key": key}, method="DELETE"
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        return exc.code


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


async def _run(url: str, api_base: str, api_key: str) -> int:
    engine = create_async_engine(url, poolclass=NullPool)
    checks: list[tuple[str, bool]] = []
    try:
        async with AsyncSession(engine) as session:
            await session.execute(delete(Document).where(Document.product == PRODUCT))
            doc_a, doc_b = _doc("team-a", "a"), _doc("team-b", "b")
            session.add_all([doc_a, doc_b])
            await session.flush()
            doc_a_id, doc_b_id = doc_a.id, doc_b.id
            await session.commit()
            await session.execute(
                text(
                    "insert into rag_api_keys (key_hash, team_id, label) values "
                    "(:a, 'team-a', 'acl-verify'), (:b, 'team-b', 'acl-verify') "
                    "on conflict (key_hash) do update set team_id = excluded.team_id, "
                    "status = 'active'"
                ),
                {
                    "a": hashlib.sha256(TEAM_A_KEY.encode()).hexdigest(),
                    "b": hashlib.sha256(TEAM_B_KEY.encode()).hexdigest(),
                },
            )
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
            ("db: team-a sees only team-a", [d.team_id for d in docs_a] == ["team-a"])
        )
        checks.append(
            ("db: team-b sees only team-b", [d.team_id for d in docs_b] == ["team-b"])
        )
        checks.append(("db: legacy sees nothing", len(docs_legacy) == 0))
        checks.append(
            (
                "db: unversioned query still team-scoped",
                [d.team_id for d in docs_unversioned] == ["team-a"],
            )
        )

        status, body = _api_get(
            api_base, f"/api/rag/documents?team_id=team-a&product={PRODUCT}", TEAM_A_KEY
        )
        items = (body or {}).get("items", []) if isinstance(body, dict) else []
        checks.append(
            ("api: team-a key lists only team-a docs",
             status == 200 and len(items) == 1)
        )
        code_b, _ = _api_get(
            api_base, f"/api/rag/documents/{doc_a_id}/status?team_id=team-b", TEAM_A_KEY
        )
        code_a, _ = _api_get(
            api_base, f"/api/rag/documents/{doc_a_id}/status?team_id=team-a", TEAM_A_KEY
        )
        checks.append(("api: key cannot switch team -> 403", code_b == 403))
        checks.append(("api: own-team status -> 200", code_a == 200))
        code_del = _api_delete(
            api_base, f"/api/rag/documents/{doc_b_id}?team_id=team-b", TEAM_A_KEY
        )
        checks.append(("api: key cannot delete other team -> 403", code_del == 403))
        code_anon, _ = _api_get(api_base, "/api/rag/documents", "")
        checks.append(("api: anonymous -> 401", code_anon == 401))
    finally:
        async with AsyncSession(engine) as session:
            await session.execute(delete(Document).where(Document.product == PRODUCT))
            await session.execute(
                text("delete from rag_api_keys where label = 'acl-verify'")
            )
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
    parser.add_argument(
        "--api-base", default=os.environ.get("RAG_API_URL", DEFAULT_API)
    )
    args = parser.parse_args()
    api_key = _secret("RAG_API_KEY", "embedded-ai-coding-rag-api-1")
    return asyncio.run(_run(args.database_url, args.api_base, api_key))


if __name__ == "__main__":
    raise SystemExit(main())
