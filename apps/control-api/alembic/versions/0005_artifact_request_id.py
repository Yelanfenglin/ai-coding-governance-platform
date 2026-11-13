"""A0a 0005：artifact 上传请求级幂等键。

0001 冻结之后才需要这一列；纯增量迁移，不改历史迁移。
- 客户端每次上传生成稳定 `client_request_id`，重试沿用同一个值；
- 唯一索引在 (team_id, client_request_id) 上，ack 丢失重试不会产生第二条记录/文件。
"""

from __future__ import annotations

import os
from pathlib import Path

from alembic import op

revision = "0005_artifact_request_id"
down_revision = "0004_org_team_grants"
branch_labels = None
depends_on = None


def _sql() -> str:
    override = os.environ.get("CONTROL_ARTIFACT_REQUEST_SQL")
    if override:
        return Path(override).read_text(encoding="utf-8")
    schema_override = os.environ.get("CONTROL_SCHEMA_SQL")
    if schema_override:
        sibling = Path(schema_override).with_name("schema-0005-artifact-request.sql")
        if sibling.exists():
            return sibling.read_text(encoding="utf-8")
    repo_root = Path(__file__).resolve().parents[4]
    sql_path = repo_root / "infra" / "control" / "schema-0005-artifact-request.sql"
    if not sql_path.exists():
        raise RuntimeError(
            f"schema sql not found: {sql_path}; set CONTROL_ARTIFACT_REQUEST_SQL"
        )
    return sql_path.read_text(encoding="utf-8")


def upgrade() -> None:
    op.execute(_sql())


def downgrade() -> None:
    op.execute("drop index if exists control.artifacts_client_request_uniq")
    op.execute("alter table control.artifacts drop column if exists client_request_id")
