"""A0a control schema.

DDL 的唯一来源是 infra/control/schema-a0a.sql（已在 PG 17.10 实测通过）。
本迁移只做两件事：执行该 DDL；downgrade 时整 schema 删除。
可用 CONTROL_SCHEMA_SQL 覆盖路径（镜像内建议把 SQL 一并 COPY 进去）。
"""

from __future__ import annotations

import os
from pathlib import Path

from alembic import op

revision = "0001_a0a_control"
down_revision = None
branch_labels = None
depends_on = None


def _schema_sql() -> str:
    override = os.environ.get("CONTROL_SCHEMA_SQL")
    if override:
        return Path(override).read_text(encoding="utf-8")
    repo_root = Path(__file__).resolve().parents[4]
    sql_path = repo_root / "infra" / "control" / "schema-a0a.sql"
    if not sql_path.exists():
        raise RuntimeError(f"schema sql not found: {sql_path}; set CONTROL_SCHEMA_SQL")
    return sql_path.read_text(encoding="utf-8")


def upgrade() -> None:
    op.execute(_schema_sql())


def downgrade() -> None:
    op.execute("drop schema if exists control cascade")
