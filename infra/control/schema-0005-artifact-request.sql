-- A0a 0005：artifact 上传请求级幂等键。
-- 背景：ack 丢失后 daemon 重试会生成第二条 DB 记录和第二个文件；用客户端请求 ID 去重。
-- 0001 已冻结，本文件为纯增量迁移。

alter table control.artifacts
  add column if not exists client_request_id text;

create unique index if not exists artifacts_client_request_uniq
  on control.artifacts (team_id, client_request_id)
  where client_request_id is not null;
