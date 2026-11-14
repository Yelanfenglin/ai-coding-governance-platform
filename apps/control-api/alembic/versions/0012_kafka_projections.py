"""K3：Kafka 消费者投影表 + 最小权限账号。

两张投影表放在独立 `control_lab` schema：

- `ticket_event_stats`：`(team_id, event_date, event_type)` 增量计数，可交换；
- `ticket_activity`：按 `event_id` 主键的活动流水，重放天然幂等；
- `consumer_dead_letters`：永久失败（合约/内容冲突/重试用尽）的数据库侧台账，
  K4 增加 DLQ topic 与定向 replay 时以此为审计源。

隔离方式沿用 approvals/projects 的应用层团队过滤：两张投影表**不启用 RLS**
（不是「NO FORCE」，是完全不 ENABLE），查询 API 显式带 `team_id`。

账号按计划 §6 的权限矩阵拆分：`control_relay` / `kafka_stats` / `kafka_activity`
各自只能读写自己需要的表；API 角色只有投影表只读权限，没有写权限。
密码默认 `kafka-lab-dev`，可在迁移前用 `set control.kafka_worker_password = '...'` 覆盖。
"""

from __future__ import annotations

from alembic import op

revision = "0012_kafka_projections"
down_revision = "0011_kafka_outbox"
branch_labels = None
depends_on = None

_UPGRADE_SQL = """
create schema if not exists control_lab;

create table if not exists control_lab.ticket_event_stats (
  team_id uuid not null,
  event_date date not null,
  event_type text not null,
  event_count bigint not null default 0,
  last_occurred_at timestamptz,
  updated_at timestamptz not null default now(),
  primary key (team_id, event_date, event_type)
);

create table if not exists control_lab.ticket_activity (
  event_id uuid primary key,
  team_id uuid not null,
  ticket_id uuid not null,
  ticket_sequence bigint not null,
  event_type text not null,
  occurred_at timestamptz not null,
  payload jsonb not null default '{}'::jsonb,
  created_at timestamptz not null default now()
);

create index if not exists ticket_activity_team_time_idx
  on control_lab.ticket_activity (team_id, occurred_at desc, event_id desc);

create index if not exists ticket_activity_ticket_idx
  on control_lab.ticket_activity (team_id, ticket_id, ticket_sequence, event_id);

create table if not exists control_lab.consumer_dead_letters (
  id bigint generated always as identity primary key,
  consumer_id text not null,
  event_id uuid,
  reason text not null,
  payload jsonb,
  created_at timestamptz not null default now(),
  unique (consumer_id, event_id)
);

do $$
declare
  pw text := coalesce(current_setting('control.kafka_worker_password', true), 'kafka-lab-dev');
  db text := current_database();
  role_name text;
begin
  foreach role_name in array array['control_relay', 'kafka_stats', 'kafka_activity'] loop
    if not exists (select 1 from pg_roles where rolname = role_name) then
      execute format('create role %I login password %L', role_name, pw);
    end if;
    execute format('grant connect on database %I to %I', db, role_name);
  end loop;
end $$;

grant usage on schema control to control_relay, kafka_stats, kafka_activity;
grant usage on schema control_lab to kafka_stats, kafka_activity;

grant select, update on control.outbox_events to control_relay;
grant select on control.domain_events to control_relay;

grant select, insert on control.processed_events to kafka_stats;
grant select, insert, update on control_lab.ticket_event_stats to kafka_stats;
grant select, insert, update on control_lab.consumer_dead_letters to kafka_stats;

grant select, insert on control.processed_events to kafka_activity;
grant select, insert on control_lab.ticket_activity to kafka_activity;
grant select, insert, update on control_lab.consumer_dead_letters to kafka_activity;

do $$
begin
  if exists (select 1 from pg_roles where rolname = 'control_api') then
    execute 'grant usage on schema control_lab to control_api';
    execute 'grant select on control_lab.ticket_event_stats to control_api';
    execute 'grant select on control_lab.ticket_activity to control_api';
  end if;
  if exists (select 1 from pg_roles where rolname = 'control_api_app') then
    execute 'grant usage on schema control_lab to control_api_app';
    execute 'grant select on control_lab.ticket_event_stats to control_api_app';
    execute 'grant select on control_lab.ticket_activity to control_api_app';
  end if;
end $$;
"""

_DOWNGRADE_SQL = """
drop table if exists control_lab.consumer_dead_letters;
drop table if exists control_lab.ticket_activity;
drop table if exists control_lab.ticket_event_stats;
drop schema if exists control_lab;
"""


def upgrade() -> None:
    op.execute(_UPGRADE_SQL)


def downgrade() -> None:
    op.execute(_DOWNGRADE_SQL)
