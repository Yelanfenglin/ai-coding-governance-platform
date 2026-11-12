-- A0a 可实施方案（冻结版 v1.0）§2 可执行 DDL + §3.5 角色/GRANT/RLS
-- PostgreSQL 16+。先跑通再转 Alembic（D2）。本文件不得改动架构，只承载已冻结设计。
-- 运行：psql -v ON_ERROR_STOP=1 -f infra/control/schema-a0a.sql

create schema if not exists control;

-- ===== 组织 / 身份 =====
create table control.organizations (
  id uuid primary key default gen_random_uuid(),
  slug text not null unique,
  name text not null,
  created_at timestamptz not null default now()
);

create table control.teams (
  id uuid primary key default gen_random_uuid(),
  org_id uuid not null references control.organizations(id) on delete restrict,
  slug text not null,
  name text not null,
  deleted_at timestamptz,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  unique (org_id, slug)
);

create table control.users (
  id uuid primary key default gen_random_uuid(),
  email text not null,
  password_hash text,
  display_name text not null,
  is_active boolean not null default true,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);
create unique index users_email_lower_uniq on control.users (lower(email));

create table control.user_identities (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references control.users(id) on delete cascade,
  issuer text not null,
  subject text not null,
  created_at timestamptz not null default now(),
  unique (issuer, subject)
);

create table control.team_memberships (
  team_id uuid not null references control.teams(id) on delete restrict,
  user_id uuid not null references control.users(id) on delete restrict,
  role text not null check (role in ('admin','member','viewer')),
  status text not null default 'active' check (status in ('active','suspended','left')),
  joined_at timestamptz not null default now(),
  left_at timestamptz,
  primary key (team_id, user_id)
);

create table control.auth_sessions (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references control.users(id) on delete cascade,
  token_hash text not null unique,
  csrf_hash text not null,
  idle_expires_at timestamptz not null,
  absolute_expires_at timestamptz not null,
  revoked_at timestamptz,
  created_at timestamptz not null default now()
);

-- ===== 项目 / 设备 / 绑定 =====
create table control.projects (
  id uuid primary key default gen_random_uuid(),
  team_id uuid not null references control.teams(id) on delete restrict,
  owner_id uuid not null,
  slug text not null,
  name text not null,
  repo_provider text check (repo_provider in ('gitea','github','none')),
  repo_external_id text,
  default_branch text,
  archived_at timestamptz,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  unique (team_id, slug),
  unique (id, team_id),
  foreign key (team_id, owner_id) references control.team_memberships(team_id, user_id)
);

create table control.devices (
  id uuid primary key default gen_random_uuid(),
  owner_id uuid not null references control.users(id) on delete restrict,
  machine_label text not null,
  public_key text not null,
  status text not null default 'active' check (status in ('active','revoked','archived')),
  last_seen_at timestamptz,
  created_at timestamptz not null default now(),
  revoked_at timestamptz,
  archived_at timestamptz
);

create table control.device_credentials (
  id uuid primary key default gen_random_uuid(),
  device_id uuid not null references control.devices(id) on delete cascade,
  credential_hash text not null unique,
  expires_at timestamptz,
  revoked_at timestamptz,
  created_at timestamptz not null default now()
);

create table control.device_team_grants (
  team_id uuid not null references control.teams(id) on delete cascade,
  device_id uuid not null references control.devices(id) on delete restrict,
  granted_by uuid not null references control.users(id),
  granted_at timestamptz not null default now(),
  status text not null default 'active' check (status in ('active','revoked')),
  revoked_by uuid references control.users(id),
  revoked_at timestamptz,
  primary key (team_id, device_id),
  unique (device_id, team_id)
);

create table control.workspace_bindings (
  id uuid primary key default gen_random_uuid(),
  device_id uuid not null references control.devices(id) on delete restrict,
  project_id uuid not null references control.projects(id) on delete restrict,
  workspace_ref text not null,
  workspace_identity_hash text not null,
  version integer not null default 1,
  archived_at timestamptz,
  created_at timestamptz not null default now(),
  unique (id, device_id),
  unique (id, project_id),
  unique (id, workspace_identity_hash)
);
create unique index workspace_bindings_active_uniq
  on control.workspace_bindings (device_id, project_id) where archived_at is null;
create unique index workspace_bindings_identity_active_uniq
  on control.workspace_bindings (device_id, workspace_identity_hash) where archived_at is null;

-- ===== 会话 / 工单 / 派工 =====
create table control.conversations (
  id uuid primary key default gen_random_uuid(),
  team_id uuid not null references control.teams(id) on delete restrict,
  project_id uuid not null,
  owner_id uuid not null references control.users(id),
  title text not null default 'New conversation',
  created_at timestamptz not null default now(),
  unique (id, project_id),
  unique (id, team_id),
  foreign key (project_id, team_id) references control.projects(id, team_id)
);

create table control.tickets (
  id uuid primary key default gen_random_uuid(),
  team_id uuid not null references control.teams(id) on delete restrict,
  project_id uuid not null,
  conversation_id uuid not null,
  owner_id uuid not null references control.users(id),
  status text not null default 'QUEUED'
    check (status in ('QUEUED','DISPATCHING','RUNNING','REVIEW','COMPLETED',
                      'BLOCKED','FAILED','CANCELLED','CANCELLING','INTERRUPTED','RECONCILING')),
  prompt_storage text not null default 'inline'
    check (prompt_storage in ('inline','artifact','purged')),
  prompt_ciphertext bytea,
  prompt_nonce bytea,
  prompt_key_version integer,
  prompt_hash text not null,
  prompt_artifact_ref uuid,
  prompt_expires_at timestamptz not null,
  prompt_purged_at timestamptz,
  prompt_class text not null default 'sensitive'
    check (prompt_class in ('internal','sensitive','secret')),
  policy_version text not null,
  idempotency_key text not null,
  request_hash text not null,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  unique (team_id, owner_id, idempotency_key),
  unique (id, team_id),
  unique (id, project_id),
  foreign key (project_id, team_id) references control.projects(id, team_id),
  foreign key (conversation_id, project_id) references control.conversations(id, project_id),
  foreign key (conversation_id, team_id) references control.conversations(id, team_id),
  check (
    (prompt_storage='inline' and prompt_ciphertext is not null and prompt_nonce is not null
      and prompt_key_version is not null and prompt_artifact_ref is null and prompt_purged_at is null)
    or (prompt_storage='artifact' and prompt_ciphertext is null and prompt_nonce is null
      and prompt_key_version is null and prompt_artifact_ref is not null and prompt_purged_at is null)
    or (prompt_storage='purged' and prompt_ciphertext is null and prompt_nonce is null
      and prompt_key_version is null and prompt_artifact_ref is null and prompt_purged_at is not null)
  )
);

create table control.assignments (
  id uuid primary key default gen_random_uuid(),
  team_id uuid not null references control.teams(id) on delete restrict,
  ticket_id uuid not null,
  project_id uuid not null,
  device_id uuid not null,
  workspace_binding_id uuid not null,
  workspace_identity_hash text not null,
  attempt_no integer not null check (attempt_no > 0),
  state text not null default 'PENDING'
    check (state in ('PENDING','OFFERED','CLAIMED','RUNNING','FINISHED',
                     'FAILED','CANCELLED','INTERRUPTED','RECONCILING')),
  effect_status text not null default 'none'
    check (effect_status in ('none','known','unknown','reconciled')),
  lease_epoch bigint not null default 1,
  delivery_id uuid not null default gen_random_uuid(),
  created_at timestamptz not null default now(),
  claimed_at timestamptz,
  finished_at timestamptz,
  unique (ticket_id, attempt_no),
  unique (id, team_id),
  unique (id, team_id, device_id),
  unique (id, team_id, project_id),
  foreign key (ticket_id, team_id) references control.tickets(id, team_id),
  foreign key (ticket_id, project_id) references control.tickets(id, project_id),
  foreign key (workspace_binding_id, device_id) references control.workspace_bindings(id, device_id),
  foreign key (workspace_binding_id, project_id) references control.workspace_bindings(id, project_id),
  foreign key (workspace_binding_id, workspace_identity_hash)
    references control.workspace_bindings(id, workspace_identity_hash),
  foreign key (device_id, team_id) references control.device_team_grants(device_id, team_id)
);
create unique index assignments_active_binding_uniq
  on control.assignments (device_id, workspace_binding_id)
  where state in ('OFFERED','CLAIMED','RUNNING','INTERRUPTED','RECONCILING');
create unique index assignments_active_workspace_uniq
  on control.assignments (device_id, workspace_identity_hash)
  where state in ('OFFERED','CLAIMED','RUNNING','INTERRUPTED','RECONCILING');

create table control.assignment_leases (
  assignment_id uuid not null references control.assignments(id) on delete cascade,
  lease_kind text not null check (lease_kind in ('dispatch','execution')),
  owner text not null,
  lease_epoch bigint not null,
  expires_at timestamptz not null,
  updated_at timestamptz not null default now(),
  primary key (assignment_id, lease_kind)
);

create table control.dispatch_commands (
  id uuid primary key default gen_random_uuid(),
  team_id uuid not null references control.teams(id) on delete restrict,
  assignment_id uuid not null,
  device_id uuid not null,
  command_key text not null unique,
  source_event_id uuid not null,
  kind text not null check (kind in ('offer','cancel')),
  state text not null default 'pending' check (state in ('pending','sent','acked','expired')),
  delivery_attempt integer not null default 0,
  expires_at timestamptz not null,
  last_sent_at timestamptz,
  ack_at timestamptz,
  last_error text,
  created_at timestamptz not null default now(),
  unique (source_event_id, kind),
  foreign key (assignment_id, team_id, device_id)
    references control.assignments(id, team_id, device_id)
);
create unique index dispatch_commands_active_uniq
  on control.dispatch_commands (assignment_id, kind)
  where state in ('pending','sent');

-- ===== 事件 / Outbox / 审计 =====
create table control.domain_events (
  id bigint generated always as identity primary key,
  event_id uuid not null unique,
  team_id uuid not null references control.teams(id) on delete restrict,
  event_type text not null,
  schema_version integer not null default 1,
  aggregate_type text not null,
  aggregate_id uuid not null,
  payload jsonb not null,
  content_class text not null default 'internal' check (content_class in ('internal','sensitive')),
  traceparent text,
  created_at timestamptz not null default now(),
  unique (event_id, team_id)
);

create table control.outbox_events (
  id bigint generated always as identity primary key,
  team_id uuid not null references control.teams(id) on delete restrict,
  event_id uuid not null,
  destination text not null default 'dispatch',
  state text not null default 'pending'
    check (state in ('pending','processing','done','dead')),
  claim_token uuid,
  attempts integer not null default 0,
  locked_by text,
  locked_until timestamptz,
  next_attempt_at timestamptz not null default now(),
  last_error text,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  unique (event_id, destination),
  foreign key (event_id, team_id) references control.domain_events(event_id, team_id)
);

alter table control.dispatch_commands
  add foreign key (source_event_id) references control.domain_events(event_id);

create table control.ticket_events (
  id bigint generated always as identity primary key,
  team_id uuid not null references control.teams(id) on delete restrict,
  ticket_id uuid not null,
  assignment_id uuid,
  source_event_id text,
  source_sequence bigint,
  ticket_sequence bigint not null,
  type text not null,
  payload jsonb not null,
  content_class text not null default 'internal' check (content_class in ('internal','sensitive')),
  artifact_ref uuid,
  emitted_at timestamptz not null,
  created_at timestamptz not null default now(),
  unique (ticket_id, ticket_sequence),
  unique (ticket_id, source_event_id),
  foreign key (ticket_id, team_id) references control.tickets(id, team_id)
);

create table control.event_stream_cursors (
  stream_id uuid primary key,
  next_sequence bigint not null default 1
);

create table control.audit_events (
  id bigint generated always as identity primary key,
  scope text not null default 'tenant' check (scope in ('platform','tenant')),
  team_id uuid references control.teams(id) on delete restrict,
  actor_user_id uuid,
  agent_id text,
  on_behalf_of_user_id uuid,
  action text not null,
  resource_type text not null,
  resource_id uuid,
  result text not null check (result in ('allow','deny','error')),
  metadata jsonb not null default '{}'::jsonb,
  traceparent text,
  created_at timestamptz not null default now(),
  check ((scope='tenant' and team_id is not null) or (scope='platform' and team_id is null))
);

-- ===== 工件 / 代际 =====
create table control.artifacts (
  id uuid primary key default gen_random_uuid(),
  team_id uuid not null references control.teams(id) on delete restrict,
  ticket_id uuid,
  kind text not null check (kind in ('prompt','diff','log','delivery')),
  content_class text not null check (content_class in ('internal','sensitive','secret')),
  storage_ref text not null,
  sha256 text not null,
  size_bytes bigint not null,
  state text not null default 'staging' check (state in ('staging','active','deleting','purged')),
  retention_until timestamptz,
  created_at timestamptz not null default now(),
  unique (id, team_id),
  foreign key (ticket_id, team_id) references control.tickets(id, team_id)
);

alter table control.tickets
  add constraint tickets_prompt_artifact_fk
  foreign key (prompt_artifact_ref, team_id) references control.artifacts(id, team_id)
  deferrable initially deferred;

alter table control.artifacts
  add constraint artifacts_ticket_fk
  foreign key (ticket_id, team_id) references control.tickets(id, team_id)
  deferrable initially deferred;

create table control.cluster_meta (
  id boolean primary key default true check (id),
  incarnation_id uuid not null,
  dispatch_enabled boolean not null default false,
  deployment_generation bigint not null default 1,
  activated_at timestamptz not null default now(),
  note text
);
insert into control.cluster_meta (id, incarnation_id) values (true, gen_random_uuid());

create table control.processed_events (
  consumer_id text not null,
  event_id uuid not null,
  schema_version integer not null,
  payload_hash text not null,
  processed_at timestamptz not null default now(),
  primary key (consumer_id, event_id)
);

-- ===== 索引 =====
create index tickets_team_status_idx on control.tickets (team_id, status, updated_at desc);
create index tickets_project_idx on control.tickets (project_id, created_at desc);
create index assignments_device_state_idx on control.assignments (device_id, state);
create index dispatch_pending_idx on control.dispatch_commands (device_id) where state in ('pending','sent');
create index ticket_events_seq_idx on control.ticket_events (ticket_id, ticket_sequence);
create index outbox_pending_idx on control.outbox_events (created_at) where state = 'pending';
create index audit_team_idx on control.audit_events (team_id, created_at desc);
create index artifacts_ticket_idx on control.artifacts (ticket_id, kind);

-- ===== §3.5 角色 / 按表授权 / RLS =====
do $$ begin
  if not exists (select from pg_roles where rolname='control_api') then
    create role control_api nologin;
  end if;
  if not exists (select from pg_roles where rolname='dispatcher') then
    create role dispatcher nologin;
  end if;
  if not exists (select from pg_roles where rolname='audit_writer') then
    create role audit_writer nologin;
  end if;
  -- 应用运行时的 login 角色：必须非超级用户、非 BYPASSRLS，否则 FORCE RLS 全被绕过。
  -- 密码仅为本地开发占位；生产部署必须 ALTER ROLE 覆盖，且不要把真实密钥提交进仓库。
  if not exists (select from pg_roles where rolname='control_api_app') then
    create role control_api_app login password 'control-local-dev';
  end if;
end $$;

do $$ begin
  execute format('grant connect on database %I to control_api_app', current_database());
end $$;
grant control_api to control_api_app;

grant usage on schema control to control_api, dispatcher, audit_writer;
grant select, insert, update on control.tickets, control.conversations, control.projects,
      control.devices, control.device_team_grants, control.workspace_bindings,
      control.assignments, control.ticket_events, control.artifacts,
      control.domain_events, control.outbox_events, control.dispatch_commands,
      control.organizations, control.teams, control.users, control.user_identities, control.team_memberships,
      control.auth_sessions, control.event_stream_cursors to control_api;
grant select, insert on control.audit_events to control_api;
grant select, update on control.assignments, control.dispatch_commands, control.outbox_events to dispatcher;
grant select on control.assignment_leases, control.domain_events to dispatcher;
grant select on control.tickets, control.projects, control.devices,
      control.device_team_grants, control.workspace_bindings to dispatcher;
-- §3.4 双重门禁要求 offer/claim 每次读 cluster_meta；processed_events 供幂等消费。
-- 原 §3.5 GRANT 清单漏了这两张表，应用角色读 cluster_meta 会 permission denied。
grant select on control.cluster_meta, control.processed_events to control_api;
grant select on control.cluster_meta to dispatcher;
grant insert on control.audit_events to audit_writer;
revoke update, delete on control.audit_events from control_api, dispatcher;

alter table control.tickets enable row level security;
alter table control.tickets force row level security;
create policy tickets_tenant on control.tickets
  using (team_id = nullif(current_setting('app.team_id', true), '')::uuid)
  with check (team_id = nullif(current_setting('app.team_id', true), '')::uuid);

alter table control.assignments enable row level security;
alter table control.assignments force row level security;
create policy assignments_tenant on control.assignments
  using (team_id = nullif(current_setting('app.team_id', true), '')::uuid)
  with check (team_id = nullif(current_setting('app.team_id', true), '')::uuid);
-- dispatcher 也用团队上下文写入，不启用 BYPASSRLS
create policy assignments_dispatcher on control.assignments
  for update to dispatcher
  using (team_id = nullif(current_setting('app.team_id', true), '')::uuid)
  with check (team_id = nullif(current_setting('app.team_id', true), '')::uuid);

alter table control.ticket_events enable row level security;
alter table control.ticket_events force row level security;
create policy ticket_events_tenant on control.ticket_events
  using (team_id = nullif(current_setting('app.team_id', true), '')::uuid)
  with check (team_id = nullif(current_setting('app.team_id', true), '')::uuid);

alter table control.artifacts enable row level security;
alter table control.artifacts force row level security;
create policy artifacts_tenant on control.artifacts
  using (team_id = nullif(current_setting('app.team_id', true), '')::uuid)
  with check (team_id = nullif(current_setting('app.team_id', true), '')::uuid);

alter table control.audit_events enable row level security;
alter table control.audit_events force row level security;
create policy audit_tenant_read on control.audit_events for select to control_api
  using (scope='tenant' and team_id = nullif(current_setting('app.team_id', true), '')::uuid);
create policy audit_tenant_insert on control.audit_events for insert to control_api
  with check (scope='tenant' and team_id = nullif(current_setting('app.team_id', true), '')::uuid);
create policy audit_platform_insert on control.audit_events for insert to audit_writer
  with check (scope='platform' and team_id is null);
