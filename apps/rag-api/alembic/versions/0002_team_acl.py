"""A1a：documents 按 team_id 隔离（RAG ACL）。

检索先按 team_id 在 Postgres 解析允许的 document_ids，Milvus 只在这些文档内搜索，
所以本迁移只改文档表，不需要重建向量集合。SQL 内联，镜像无需携带 infra/ 文件。
"""

from __future__ import annotations

from alembic import op

revision = "0002_team_acl"
down_revision = "0001_documents_chunks"
branch_labels = None
depends_on = None

_UPGRADE_SQL = """
alter table documents
  add column if not exists team_id varchar(128) not null default 'legacy';

alter table documents
  drop constraint if exists uq_documents_product_version_file_sha256;

drop index if exists uq_documents_current_product;
drop index if exists ix_documents_product_version;

create unique index if not exists uq_documents_team_product_version_sha256
  on documents (team_id, product, version, file_sha256);

create unique index if not exists uq_documents_team_current_product
  on documents (team_id, product)
  where current is true;

create index if not exists ix_documents_team_product_version
  on documents (team_id, product, version);
"""

_DOWNGRADE_SQL = """
drop index if exists ix_documents_team_product_version;
drop index if exists uq_documents_team_current_product;
drop index if exists uq_documents_team_product_version_sha256;
alter table documents drop column if exists team_id;
"""


def upgrade() -> None:
    op.execute(_UPGRADE_SQL)


def downgrade() -> None:
    op.execute(_DOWNGRADE_SQL)
