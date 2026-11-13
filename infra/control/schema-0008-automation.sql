-- A1b 0008：自动化规则（规则 CRUD + 触发匹配）+ tickets.auto_created 标志。
-- 与 0007 一致：automation_rules 不做 FORCE RLS（项目/会话/审批同款），API 层强制 team_id 过滤。

create table if not exists control.automation_rules (
  id uuid primary key default gen_random_uuid(),
  team_id uuid not null references control.teams(id) on delete cascade,
  name text not null,
  enabled boolean not null default true,
  trigger_source text not null
    check (trigger_source in
      ('manual','issue_opened','pr_opened','pr_merged','ci_failed','ticket_created')),
  match jsonb not null default '{}'::jsonb,
  action jsonb not null,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  unique (team_id, name)
);

create index if not exists ix_automation_rules_team
  on control.automation_rules (team_id);

grant select, insert, update, delete on control.automation_rules to control_api;

alter table control.tickets add column if not exists auto_created boolean not null default false;
