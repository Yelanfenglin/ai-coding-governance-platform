"""A0a 0003：assignment_leases 授权修复。

纯增量：0001 的 GRANT 清单只给了 dispatcher，claim 时 control_api 写 execution lease
会 permission denied。0002 已在线上库执行过，按迁移不可变原则另起 0003。
"""

from __future__ import annotations

import os
from pathlib import Path

from alembic import op

revision = "0003_assignment_lease_grants"
down_revision = "0002_pairing_codes"
branch_labels = None
depends_on = None


def _sql() -> str:
    override = os.environ.get("CONTROL_GRANTS_SQL")
    if override:
        return Path(override).read_text(encoding="utf-8")
    schema_override = os.environ.get("CONTROL_SCHEMA_SQL")
    if schema_override:
        sibling = Path(schema_override).with_name("schema-0003-grants.sql")
        if sibling.exists():
            return sibling.read_text(encoding="utf-8")
    repo_root = Path(__file__).resolve().parents[4]
    sql_path = repo_root / "infra" / "control" / "schema-0003-grants.sql"
    if not sql_path.exists():
        raise RuntimeError(f"schema sql not found: {sql_path}; set CONTROL_GRANTS_SQL")
    return sql_path.read_text(encoding="utf-8")


def upgrade() -> None:
    op.execute(_sql())


def downgrade() -> None:
    op.execute("revoke select, insert, update on control.assignment_leases from control_api")
