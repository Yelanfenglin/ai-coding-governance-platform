"""A1b 0009：Git 集成 + delivery 去重（SQL 内联，镜像无需 infra/）。"""

from __future__ import annotations

from alembic import op

revision = "0009_git_integrations"
down_revision = "0008_automation"
branch_labels = None
depends_on = None

_UPGRADE_SQL = """
create table if not exists control.git_integrations (
  id uuid primary key default gen_random_uuid(),
  team_id uuid not null references control.teams(id) on delete cascade,
  project_id uuid not null references control.projects(id) on delete cascade,
  provider text not null check (provider in ('gitea', 'github')),
  external_repo_id text not null,
  webhook_secret_ct bytea not null,
  webhook_secret_nonce bytea not null,
  key_version integer not null,
  created_at timestamptz not null default now(),
  unique (provider, external_repo_id)
);
create table if not exists control.git_deliveries (
  delivery_id text primary key,
  provider text not null,
  received_at timestamptz not null default now()
);
grant select, insert, update on control.git_integrations to control_api;
grant select, insert on control.git_deliveries to control_api;
"""

_DOWNGRADE_SQL = """
drop table if exists control.git_deliveries;
drop table if exists control.git_integrations;
"""


def upgrade() -> None:
    op.execute(_UPGRADE_SQL)


def downgrade() -> None:
    op.execute(_DOWNGRADE_SQL)
