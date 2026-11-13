"""A1a：把存量 RAG 文档从 ``legacy`` 回填到指定团队。

默认 dry-run，必须 ``--apply`` 才写库；支持按 product/version 缩小范围。
"""

from __future__ import annotations

import argparse

from sqlalchemy import create_engine, text

DEFAULT_URL = "postgresql+psycopg://rag:ragcompose2026@127.0.0.1:5433/rag_kb"


def _where(product: str | None, version: str | None) -> tuple[str, dict[str, object]]:
    clause = "team_id = :source"
    params: dict[str, object] = {"source": "legacy"}
    if product:
        clause += " and product = :product"
        params["product"] = product
    if version:
        clause += " and version = :version"
        params["version"] = version
    return clause, params


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--database-url", default=DEFAULT_URL)
    parser.add_argument("--team", required=True, help="目标 team_id（rag-api 的 team 作用域）")
    parser.add_argument("--from-team", default="legacy", help="来源作用域，默认 legacy")
    parser.add_argument("--product")
    parser.add_argument("--version")
    parser.add_argument("--apply", action="store_true", help="实际写入；缺省仅统计")
    args = parser.parse_args()

    where, params = _where(args.product, args.version)
    params["source"] = args.from_team
    params["team"] = args.team
    engine = create_engine(args.database_url, future=True)
    try:
        with engine.begin() as conn:
            count = conn.execute(
                text(f"select count(*) from documents where {where}"), params
            ).scalar_one()
            print(f"candidates: {count} (from={args.from_team} to={args.team})")
            if not args.apply:
                print("dry-run: pass --apply to update")
                return 0
            result = conn.execute(
                text(f"update documents set team_id = :team where {where}"), params
            )
            print(f"updated: {result.rowcount}")
    finally:
        engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
