"""A1a 0007：审批表（工单级请求 + 管理员裁决）。

SQL 内联，镜像无需携带 infra/ 目录。
"""

from __future__ import annotations

from alembic import op

revision = "0007_approvals"
down_revision = "0006_cluster_draining"
branch_labels = None
depends_on = None

_UPGRADE_SQL = """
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
"""

_DOWNGRADE_SQL = "drop table if exists control.approvals;"


def upgrade() -> None:
    op.execute(_UPGRADE_SQL)


def downgrade() -> None:
    op.execute(_DOWNGRADE_SQL)
