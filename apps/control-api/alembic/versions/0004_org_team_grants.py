"""A0a 0004：organizations / teams 的 control_api 写权限补齐。

0001 在 59bbba1 之后才把这两张表加入 GRANT，已执行 0001 的库不会重跑，
因此用增量迁移补齐；全新库执行也幂等。
"""

from __future__ import annotations

import os
from pathlib import Path

from alembic import op

revision = "0004_org_team_grants"
down_revision = "0003_assignment_lease_grants"
branch_labels = None
depends_on = None


def _sql() -> str:
    override = os.environ.get("CONTROL_GRANT_FIXES_SQL")
    if override:
        return Path(override).read_text(encoding="utf-8")
    schema_override = os.environ.get("CONTROL_SCHEMA_SQL")
    if schema_override:
        sibling = Path(schema_override).with_name("schema-0004-grant-fixes.sql")
        if sibling.exists():
            return sibling.read_text(encoding="utf-8")
    repo_root = Path(__file__).resolve().parents[4]
    sql_path = repo_root / "infra" / "control" / "schema-0004-grant-fixes.sql"
    if not sql_path.exists():
        raise RuntimeError(f"schema sql not found: {sql_path}; set CONTROL_GRANT_FIXES_SQL")
    return sql_path.read_text(encoding="utf-8")


def upgrade() -> None:
    op.execute(_sql())


def downgrade() -> None:
    op.execute(
        "revoke insert, update on control.organizations, control.teams from control_api"
    )
