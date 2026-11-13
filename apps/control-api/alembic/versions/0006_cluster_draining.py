"""A0b 0006：cluster_meta.draining（滚动发布 drain）。

纯增量迁移；0001 冻结不改。draining 为库内全局事实，dispatch_gate 与
/health/ready 都读它，保证多副本看到同一个「停止派工」状态。
"""

from __future__ import annotations

import os
from pathlib import Path

from alembic import op

revision = "0006_cluster_draining"
down_revision = "0005_artifact_request_id"
branch_labels = None
depends_on = None


def _sql() -> str:
    override = os.environ.get("CONTROL_DRAINING_SQL")
    if override:
        return Path(override).read_text(encoding="utf-8")
    schema_override = os.environ.get("CONTROL_SCHEMA_SQL")
    if schema_override:
        sibling = Path(schema_override).with_name("schema-0006-draining.sql")
        if sibling.exists():
            return sibling.read_text(encoding="utf-8")
    repo_root = Path(__file__).resolve().parents[4]
    sql_path = repo_root / "infra" / "control" / "schema-0006-draining.sql"
    if not sql_path.exists():
        raise RuntimeError(f"schema sql not found: {sql_path}; set CONTROL_DRAINING_SQL")
    return sql_path.read_text(encoding="utf-8")


def upgrade() -> None:
    op.execute(_sql())


def downgrade() -> None:
    op.execute("alter table control.cluster_meta drop column if exists draining")
