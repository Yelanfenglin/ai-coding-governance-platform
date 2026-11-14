-- K3：Kafka 消费者投影表（与 0012_kafka_projections 迁移等价，供 CI 裸 SQL 路径使用）。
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
