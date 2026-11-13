-- A1b 0010：平台管理员标志。
-- drain 是集群级操作，不能由任意团队 admin 触发；只认显式平台管理员。
alter table control.users
  add column if not exists is_platform_admin boolean not null default false;
