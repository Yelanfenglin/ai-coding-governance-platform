-- A1a RAG ACL：documents 按 team_id 隔离。
-- 检索入口先按 team_id 解析允许的 document_ids，再交给 Milvus 搜索，
-- 因此不需要重建 Milvus collection（向量只会在允许的文档范围内被检索）。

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
