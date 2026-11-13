"""A1a 0003：RAG API key → 团队绑定。SQL 内联，镜像不依赖 infra/。"""

from __future__ import annotations

from alembic import op

revision = "0003_api_keys"
down_revision = "0002_team_acl"
branch_labels = None
depends_on = None

_UPGRADE_SQL = """
create table if not exists rag_api_keys (
  key_hash text primary key,
  team_id text not null,
  label text,
  status text not null default 'active'
    check (status in ('active', 'revoked')),
  created_at timestamptz not null default now()
);
create index if not exists ix_rag_api_keys_team
  on rag_api_keys (team_id, status);
"""

_DOWNGRADE_SQL = "drop table if exists rag_api_keys;"


def upgrade() -> None:
    op.execute(_UPGRADE_SQL)


def downgrade() -> None:
    op.execute(_DOWNGRADE_SQL)
