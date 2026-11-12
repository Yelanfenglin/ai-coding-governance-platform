"""A0a 0002：设备配对码。

纯增量迁移——0001 冻结为 24 表快照（执行 infra/control/schema-a0a.sql），
本迁移只补 control.pairing_codes，并修复 0001 漏掉的 device_credentials 授权。
可用 CONTROL_PAIRING_SQL 覆盖路径。
"""

from __future__ import annotations

import os
from pathlib import Path

from alembic import op

revision = "0002_pairing_codes"
down_revision = "0001_a0a_control"
branch_labels = None
depends_on = None


def _sql() -> str:
    override = os.environ.get("CONTROL_PAIRING_SQL")
    if override:
        return Path(override).read_text(encoding="utf-8")
    # 容器里 0001 用 CONTROL_SCHEMA_SQL 指向只读挂载目录；0002 优先复用同一目录，
    # 否则按仓库相对路径推导会在容器里落到 /infra/... 而找不到文件。
    schema_override = os.environ.get("CONTROL_SCHEMA_SQL")
    if schema_override:
        sibling = Path(schema_override).with_name("schema-0002-pairing.sql")
        if sibling.exists():
            return sibling.read_text(encoding="utf-8")
    repo_root = Path(__file__).resolve().parents[4]
    sql_path = repo_root / "infra" / "control" / "schema-0002-pairing.sql"
    if not sql_path.exists():
        raise RuntimeError(f"schema sql not found: {sql_path}; set CONTROL_PAIRING_SQL")
    return sql_path.read_text(encoding="utf-8")


def upgrade() -> None:
    op.execute(_sql())


def downgrade() -> None:
    op.execute("drop table if exists control.pairing_codes")
