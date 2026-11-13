-- A1a 0007：工单审批（请求/列表/裁决）+ 最小权限。
-- 审批表不做 FORCE RLS（与 projects/conversations 一致），API 层强制 team_id 过滤。

create table if not exists control.approvals (
  id uuid primary key default gen_random_uuid(),
  team_id uuid not null references control.teams(id) on delete cascade,
  ticket_id uuid not null references control.tickets(id) on delete cascade,
  requested_by uuid not null references control.users(id),
  action text not null,
  reason text,
  status text not null default 'pending'
    check (status in ('pending', 'approved', 'rejected')),
  decided_by uuid references control.users(id),
  decided_at timestamptz,
  created_at timestamptz not null default now(),
  expires_at timestamptz
);

create index if not exists ix_approvals_team_status
  on control.approvals (team_id, status);
create index if not exists ix_approvals_ticket
  on control.approvals (ticket_id, created_at desc);

grant select, insert, update on control.approvals to control_api;
