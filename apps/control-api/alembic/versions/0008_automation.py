"""A1b 0008：自动化规则表 + tickets.auto_created 标志。

SQL 内联，镜像无需携带 infra/ 目录。
"""

from __future__ import annotations

from alembic import op

revision = "0008_automation"
down_revision = "0007_approvals"
branch_labels = None
depends_on = None

_UPGRADE_SQL = """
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
"""

_DOWNGRADE_SQL = """
alter table control.tickets drop column if exists auto_created;
drop table if exists control.automation_rules;
"""


def upgrade() -> None:
    op.execute(_UPGRADE_SQL)


def downgrade() -> None:
    op.execute(_DOWNGRADE_SQL)
