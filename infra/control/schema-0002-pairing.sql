-- A0a 迁移 0002：设备配对码（对 0001 的纯增量，不改 24 表快照）。
-- 0001 执行的是 infra/control/schema-a0a.sql；那份文件必须保持冻结，
-- 否则重放 0001 会得到漂移后的 schema、0002 变成空操作。
--
-- 设计要点：
-- - 只存 sha256 哈希，明文只在创建响应里出现一次；
-- - expires_at + consumed_at 实现 TTL 与一次性消费（CAS 更新）；
-- - 不启用 RLS：配对消费发生在未认证上下文，且 §3.5 的 FORCE RLS 只覆盖
--   5 张核心表。所有管理端点仍强制 require_team_role + 显式 team_id。

create table if not exists control.pairing_codes (
  id uuid primary key default gen_random_uuid(),
  team_id uuid not null references control.teams(id) on delete restrict,
  created_by uuid not null references control.users(id) on delete restrict,
  code_hash text not null unique,
  expires_at timestamptz not null,
  consumed_at timestamptz,
  consumed_by_device_id uuid references control.devices(id) on delete set null,
  created_at timestamptz not null default now(),
  constraint pairing_codes_ttl_positive check (expires_at > created_at)
);

create index if not exists pairing_codes_active_idx
  on control.pairing_codes (team_id, expires_at) where consumed_at is null;

-- 0001 的按表 GRANT 清单漏了 device_credentials，配对时插凭据会 permission denied。
grant select, insert, update on control.pairing_codes to control_api;
grant select, insert, update on control.device_credentials to control_api;
